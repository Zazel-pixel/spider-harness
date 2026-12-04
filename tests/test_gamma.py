from decimal import Decimal
from difflib import unified_diff
from http.client import IncompleteRead
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from mygalia.bancs.benchmark import compare
from mygalia.harness import (
    Harness, ReviewFinding, Verification, fit_packet, fit_review_packet, fit_wide_review, review_retracts, source_preview,
    visible_work_read,
)
from mygalia.models import BudgetExhausted, Frontier, ModelError, Rates, Usage
from mygalia.pi import AnthropicPiBridge, OpenAIPiBridge, anthropic_stream_counts, pi_usage
from mygalia.sandbox import CommandResult
from mygalia.worker_entry import EditCheckpoint, IndependentCheckPassed
from mygalia.workers import OllamaBridge, WorkerReport, Workers as LocalWorkers
from mygalia.workspace import Workspace


class Scripted:
    def __init__(self, actions):
        self.actions = iter(actions)
        self.usage = Usage()
        self.input_bytes = 4000
        self.requests = []
        self.light_reviews = []
        self.phases = []

    def call(self, system, prompt, *, light_review=False, phase=None):
        self.requests.append(json.loads(prompt))
        self.light_reviews.append(light_review)
        self.phases.append(phase)
        self.usage.calls += 1
        self.usage.input += len(prompt)
        self.usage.output += 20
        return json.dumps(next(self.actions))


class Workers:
    def __init__(self):
        self.calls = []

    def run(self, worker, root, task, *, verify=None, repair=False, stop_on_pass=False):
        self.calls.append((worker, task))
        if worker == "spider":
            return WorkerReport(worker, 0, {"files": ["app.py"], "links": []}, Usage())
        (root / "app.py").write_text("value = 2\n")
        return WorkerReport(worker, 0, {"reply": "Corrected value"}, Usage(calls=1, input=200))


class Check:
    def run(self, root, *args, **kwargs):
        return CommandResult(0 if (root / "app.py").read_text() == "value = 2\n" else 1, "check")


class GammaTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "app.py").write_text("value = 1\n")

    def test_supplemental_verification_uses_the_same_timeout_and_its_own_mounts(self):
        primary_mounts = ((self.root / "primary.py", "/primary.py"),)
        public_mounts = ((self.root / "public.py", "/public.py"),)
        public = Verification(("public",), mounts=public_mounts, timeout=9)
        verifier = Verification(("primary",), mounts=primary_mounts, timeout=5, supplemental=public)
        rejection = CommandResult(1, "AssertionError: expected a complete return value")
        sandbox = Mock()
        sandbox.run.side_effect = [CommandResult(0, "primary passed"), rejection]
        with patch("mygalia.harness.monotonic", side_effect=[10, 11, 13]):
            self.assertEqual(verifier.run(sandbox, self.root), rejection)
        self.assertEqual([call.args[1] for call in sandbox.run.call_args_list], [["primary"], ["public"]])
        self.assertEqual([call.kwargs["timeout"] for call in sandbox.run.call_args_list], [4, 2])
        self.assertEqual([call.kwargs["mounts"] for call in sandbox.run.call_args_list],
                         [primary_mounts, public_mounts])

    def test_supplemental_verification_short_circuits_rejection_timer_and_stale_revisions(self):
        source = self.root / "app.py"
        public = Verification(("public",))
        verifier = Verification(("primary",), timeout=5, supplemental=public)
        for scenario, expected, expected_calls in (
            ("primary_rejected", 1, ["primary"]),
            ("remaining_timeout", 124, ["primary"]),
            ("supplemental_timeout", 124, ["primary", "public"]),
            ("changed_after_primary", 125, ["primary"]),
            ("changed_after_public", 125, ["primary", "public"]),
        ):
            with self.subTest(scenario=scenario):
                source.write_text("value = 1\n")
                calls = []

                def check(_root, argv, **_kwargs):
                    stage, = argv
                    calls.append(stage)
                    if scenario == "primary_rejected" and stage == "primary":
                        return CommandResult(1, "AssertionError: primary rejected the revision")
                    if scenario == "supplemental_timeout" and stage == "public":
                        return CommandResult(124, "Command timed out", timed_out=True)
                    if scenario == f"changed_after_{stage}":
                        source.write_text("value = 2\n")
                    return CommandResult(0, "passed")

                sandbox = Mock()
                sandbox.run.side_effect = check
                times = [10, 11, 16] if scenario == "remaining_timeout" else [10, 11, 12]
                with patch("mygalia.harness.monotonic", side_effect=times):
                    result = verifier.run(sandbox, self.root)
                self.assertEqual((result.code, result.timed_out), (expected, expected == 124))
                self.assertEqual(calls, expected_calls)

    def test_work_packet_preserves_the_final_assertion_when_a_traceback_shrinks(self):
        assertion = "AssertionError: compteurs invalides"
        traceback = "Traceback follows\n" + "    omitted explanatory stack frame\n" * 15 + assertion + "\n"
        data = {"task": "Fix the counter.", "verification": traceback}
        for available in (250, 108):
            with self.subTest(available=available):
                prompt = fit_packet(data, {"verification": 160}, available, self.root)
                self.assertLessEqual(len(prompt.encode()), available)
                self.assertTrue(json.loads(prompt)["verification"].endswith(assertion))

    def test_worker_order_map_and_independent_check(self):
        workers = Workers()
        client = Scripted([{"action": "finish", "summary": "Corrected"}])
        result = Harness(Check(), client, workers, max_calls=2).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(result.status, "verified")
        self.assertEqual([name for name, _ in workers.calls], ["spider", "tarantula"])
        self.assertIn("app.py", workers.calls[1][1])
        self.assertIn("1 value = 1", workers.calls[1][1])
        self.assertEqual(result.frontier["calls"], 1)
        self.assertIn("+value = 2", client.requests[0]["patch"])
        self.assertEqual(client.requests[0]["small_files"], "app.py\nvalue = 2\n")
        self.assertEqual(client.light_reviews, [True])

    def test_worker_none_keeps_mapping_edits_and_review_without_model_work(self):
        client = Scripted([
            {"action": "delegate", "instruction": "Set the value"},
            {"action": "mutate", "operation": "set", "style": "Read inputs"},
            {"action": "change", "items": [{"path": "app.py", "old": "value = 1", "new": "value = 2"}]},
            {"action": "finish"},
        ])
        client.input_bytes = 8000
        workers = Workers()
        style = self.root / "local-style.md"
        report = Harness(Check(), client, workers, max_calls=5, vorace=True, profile="code", mutant=True,
                         style_file=style, worker_policy="none").run(self.root, "Set value to two", Verification(("verify",)))
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.settings["worker_policy"], "none")
        self.assertFalse(report.settings["mutant"])
        self.assertEqual([kind for kind, _ in workers.calls], ["spider"])
        self.assertEqual(sum(row["usage"]["calls"] for row in report.workers), 0)
        self.assertFalse(style.exists())
        self.assertFalse(client.requests[0]["delegate_available"])
        self.assertIn("+value = 2", client.requests[-1]["patch"])
        self.assertEqual(client.phases, ["direct_work", "direct_work", "direct_work", "review"])

    def test_first_review_keeps_the_diff_for_a_file_outside_spiders_map(self):
        for index in range(17):
            (self.root / f"support-{index:02}.py").write_text(f"VALUE = {index}\n")

        class IncompleteMap(Workers):
            def run(self, worker, root, task, **options):
                result = super().run(worker, root, task, **options)
                if worker == "spider":
                    result.data["files"] = ["support-00.py"]
                return result

        client = Scripted([{"action": "finish"}])
        report = Harness(Check(), client, IncompleteMap(), max_calls=2).run(
            self.root, "Set value to two", Verification(("verify",)),
        )

        self.assertEqual(report.status, "verified")
        self.assertIn("--- app.py\n+++ app.py", client.requests[0]["patch"])
        self.assertIn("-value = 1\n+value = 2", client.requests[0]["patch"])

    def test_economical_review_does_not_repeat_context_from_a_complete_file(self):
        original = "keep_existing_setting = True\nvalue = 1\nkeep_other_setting = False\n"
        changed = original.replace("value = 1", "value = 2")
        (self.root / "app.py").write_text(original)

        class UpdatingWorkers(Workers):
            def run(self, worker, root, task, **options):
                if worker == "spider":
                    return super().run(worker, root, task, **options)
                (root / "app.py").write_text(changed)
                return WorkerReport(worker, 0, {}, Usage())

        class ValuesCheck:
            def run(self, root, *args, **kwargs):
                return CommandResult(int((root / "app.py").read_text() != changed), "")

        client = Scripted([{"action": "finish"}])
        report = Harness(ValuesCheck(), client, UpdatingWorkers(), max_calls=2).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(report.status, "verified")
        first = client.requests[0]
        self.assertEqual(first["small_files"], f"app.py\n{changed}")
        self.assertIn("-value = 1\n+value = 2", first["patch"])
        self.assertNotIn("keep_existing_setting", first["patch"])

    def test_first_review_prefers_two_complete_files_over_repeated_diff_context(self):
        names = ("app.py", "legacy.py", "zzz_regular.py")
        for path in names[:2]:
            data = "value = 1\n" + ("# " + "padding for unchanged context " * 5 + "\n") * 4
            (self.root / path).write_text(data + "RETAIN_LEGACY_CLIENT = True\n")
        (self.root / names[2]).write_text(
            "legacy_policy = True\nvalue = 1\n" + ("# " + "unrelated " * 6 + "\n") * 20,
        )

        class UpdatingWorkers(Workers):
            def run(self, worker, root, task, **options):
                if worker == "spider":
                    return super().run(worker, root, task, **options)
                for name in names:
                    path = root / name
                    path.write_text(path.read_text().replace("value = 1", "value = 2"))
                return WorkerReport(worker, 0, {}, Usage())

        class ValuesCheck:
            def run(self, root, *args, **kwargs):
                return CommandResult(
                    0 if all("value = 2" in (root / path).read_text().splitlines() for path in names) else 1, "",
                )

        client = Scripted([{"action": "finish"}])
        report = Harness(ValuesCheck(), client, UpdatingWorkers(), max_calls=2).run(
            self.root, "Set both values to two. " + "Preserve the rest of each source file. " * 32,
            Verification(("verify",)),
        )

        self.assertEqual(report.status, "verified")
        first = client.requests[0]
        self.assertEqual(first["patch"].count("-value = 1\n+value = 2"), 3)
        self.assertNotIn("padding for unchanged context", first["patch"])
        self.assertIn(" legacy_policy = True", first["patch"])
        self.assertEqual(first["small_files"].count("RETAIN_LEGACY_CLIENT = True"), 2)
        self.assertNotIn(names[2], first["small_files"])

    def test_original_source_capture_rejects_text_changed_after_the_snapshot(self):
        workspace = Workspace(self.root)
        digest = workspace.snapshot()["app.py"]
        self.assertEqual(source_preview(workspace, "app.py", expected_digest=digest), ["value = 1"])
        (self.root / "app.py").write_text("value = 999\n")
        self.assertIsNone(source_preview(workspace, "app.py", expected_digest=digest))

    def test_vorace_first_review_keeps_three_whole_files_and_exact_diffs_under_8000_bytes(self):
        names = ("app.py", "policy.py", "query.py")
        original = {name: f'RULE = "{"a" * 300}"\n' + '# unchanged explanation\n' * 30 + 'KEEP = True\n'
                    for name in names}
        corrected = {name: text.replace('a' * 300, 'b' * 300) for name, text in original.items()}
        task = "Update the rule and preserve the existing public interfaces. " * 11

        class UpdatingWorkers(Workers):
            def run(self, worker, root, instruction, **options):
                if worker == "spider":
                    return super().run(worker, root, instruction, **options)
                for name, source in corrected.items():
                    (root / name).write_text(source)
                return WorkerReport(worker, 0, {}, Usage())

        class ThreeFileCheck:
            def run(self, root, *_args, **_kwargs):
                ok = all((root / name).read_text() == source for name, source in corrected.items())
                return CommandResult(int(not ok), "")

        class CapturingFrontier(Scripted):
            def call(self, system, prompt, **kwargs):
                self.request_bytes = len(system.encode()) + len(prompt.encode())
                return super().call(system, prompt, **kwargs)

        exact_diff = "\n".join(line for name in names for line in unified_diff(
            original[name].splitlines(), corrected[name].splitlines(), fromfile=name, tofile=name, n=0, lineterm="",
        ))
        self.assertGreater(len(exact_diff.encode()), 1600)
        self.assertTrue(all(len(source.encode()) > 750 for source in corrected.values()))
        for cap, wide in ((8000, True), (4000, False)):
            with self.subTest(input_bytes=cap):
                for name, source in original.items():
                    (self.root / name).write_text(source)
                frontier = CapturingFrontier([{"action": "stop", "summary": "The policy needs review.",
                                               "path": "policy.py", "quote": "KEEP = True"}])
                frontier.input_bytes = cap
                report = Harness(ThreeFileCheck(), frontier, UpdatingWorkers(), max_calls=3, vorace=True).run(
                    self.root, task, Verification(("verify",)),
                )
                self.assertEqual(frontier.phases, ["review"])
                self.assertLessEqual(frontier.request_bytes, cap)
                self.assertEqual(report.verification["code"], 0)
                self.assertEqual(report.status, "stopped")
                packet = frontier.requests[0]
                self.assertEqual(packet["task"], task)
                if wide:
                    self.assertEqual(packet["patch"], exact_diff)
                    self.assertEqual(packet["small_files"], "\n\n".join(f"{name}\n{corrected[name]}" for name in names))
                    self.assertEqual(packet["uncovered_files"], 0)
                else:
                    self.assertNotIn("uncovered_files", packet)
                    self.assertEqual(packet["small_files"], "")

    def test_wide_review_preserves_separate_file_evidence_and_reports_omissions(self):
        original = {"app.py": 'VALUE = "' + 'a' * 1050 + '"\n',
                    "beta.py": "value = 1\n" + "# unchanged context\n" * 100,
                    "large.py": 'VALUE = "' + 'a' * 2200 + '"\n'}
        changed = {path: text.replace('a' * 100, 'b' * 100).replace("value = 1", "value = 2")
                   for path, text in original.items()}
        for path, text in original.items():
            (self.root / path).write_text(text)
        workspace = Workspace(self.root)
        before = workspace.snapshot()
        for path, text in changed.items():
            (self.root / path).write_text(text)
        data = {"task": "Preserve the complete task.", "patch": "", "small_files": "", "files": ", ".join(changed)}
        limits = {"patch": 1600, "files": 260}
        available = 1750

        starting_sources = {path: text.splitlines() for path, text in original.items()}
        prompt, supplied = fit_wide_review(workspace, starting_sources, before, list(changed), data, limits, available)
        packet = json.loads(prompt)
        self.assertLessEqual(len(prompt.encode()), available)
        self.assertEqual(packet["task"], data["task"])
        self.assertEqual(packet["patch"], "\n".join(unified_diff(
            starting_sources["beta.py"], changed["beta.py"].splitlines(),
            fromfile="beta.py", tofile="beta.py", n=3, lineterm="",
        )))
        self.assertEqual(packet["small_files"], "app.py\n" + changed["app.py"])
        self.assertEqual(supplied, (packet["small_files"],))
        self.assertEqual(packet["uncovered_files"], 1)
        self.assertIn("large.py", packet["files"])

        def grow_after_masking(packet):
            return {**packet, "task": packet["task"] + "z" * 600}

        prompt, _ = fit_wide_review(workspace, starting_sources, before, list(changed), data, limits, available,
                                   mask=grow_after_masking)
        packet = json.loads(prompt)
        outgoing = json.dumps(grow_after_masking(packet), ensure_ascii=False, separators=(",", ":"))
        self.assertLessEqual(len(outgoing.encode()), available)
        self.assertEqual(packet["task"], data["task"])
        self.assertEqual(packet["uncovered_files"], 2)

    def test_contract_first_review_keeps_complete_verified_policy_in_a_tight_packet(self):
        names = ["first.py", "second.py"]
        baselines = {name: ["# " + "base " * 60, "version = 1"] for name in names}
        for name, lines in baselines.items():
            (self.root / name).write_text("\n".join(lines) + "\n")
        contract = "Use exactly the declared version.\n" + "Rules must be preserved.\n" * 90
        policy = self.root / "rules.md"
        policy.write_text(contract)
        workspace = Workspace(self.root)
        before = workspace.snapshot()
        for name, lines in baselines.items():
            (self.root / name).write_text(lines[0] + "\nversion = 2\n")
        checked = workspace.snapshot()
        args = (workspace, baselines, before, names, {"task": "Apply rules.md."}, {}, 2600)
        options = {"inputs": ("rules.md",), "input_digests": checked}
        baseline, baseline_files = fit_wide_review(*args, **options)
        self.assertNotIn("rules.md\n" + contract, baseline_files)
        self.assertEqual(json.loads(baseline)["uncovered_files"], 0)

        packet, files = fit_wide_review(*args, **options, contract_first=True)
        self.assertLessEqual(len(packet.encode()), args[-1])
        review = json.loads(packet)
        self.assertEqual(review["task"], "Apply rules.md.")
        self.assertIn("rules.md\n" + contract, files)
        self.assertEqual(review["uncovered_files"], 1)
        self.assertIn("+version = 2", review["patch"])

        policy.write_text("Edited after verification.\n")
        stale, stale_files = fit_wide_review(*args, **options, contract_first=True)
        self.assertEqual((stale, stale_files), (baseline, baseline_files))

    def test_removes_newly_unreachable_returns_locally_before_the_first_review(self):
        baseline = ("def select(flag):\n"
                    "    number = 1 if flag else 2\n"
                    "    return number\n\n"
                    "def untouched():\n"
                    "    return 3\n"
                    "    return 4\n")
        (self.root / "app.py").write_text(baseline)
        testcase = self

        class InsertingWorker(Workers):
            def run(self, worker, root, task, **options):
                if worker == "spider":
                    return super().run(worker, root, task, **options)
                (root / "app.py").write_text(baseline.replace("    return number", "    return -number\n    return number"))
                return WorkerReport(worker, 0, {}, Usage())

            def run_focused_repair(self, root, task, *, verify):
                testcase.assertEqual(verify().code, 0)
                testcase.assertIn("app.py\n    return -number\n    return number", task)
                testcase.assertNotIn("return 4", task)
                path = root / "app.py"
                path.write_text(path.read_text().replace("    return number\n", ""))
                return WorkerReport("tarantula", 0, {}, Usage())

        class ReturnsCheck:
            def run(self, root, *args, **kwargs):
                return CommandResult(int("return -number" not in (root / "app.py").read_text()), "")

        client = Scripted([{"action": "finish"}])
        report = Harness(ReturnsCheck(), client, InsertingWorker(), max_calls=2).run(
            self.root, "Return the negative value from select", Verification(("verify",)),
        )
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.frontier["calls"], 1)
        self.assertTrue(report.workers[-1]["focused"])
        self.assertIn("-    return number\n+    return -number", client.requests[0]["patch"])
        self.assertIn("    return 3\n    return 4", (self.root / "app.py").read_text())

    def test_followup_review_reuses_only_requested_evidence(self):
        client = Scripted([
            {"action": "inspect", "items": [{"kind": "read", "path": "app.py"}]},
            {"action": "finish", "summary": "Corrected"},
        ])
        result = Harness(Check(), client, Workers(), max_calls=2).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(result.status, "verified")
        self.assertEqual([entry["phase"] for entry in result.frontier_phases], ["review", "review"])
        self.assertEqual([entry["request_phase"] for entry in result.frontier_phases], ["review", "final_review"])
        self.assertEqual([entry["action"] for entry in result.frontier_phases], ["inspect", "finish"])
        self.assertEqual(sum(entry["calls"] for entry in result.frontier_phases), result.frontier["calls"])
        self.assertEqual(sum(entry["tokens"] for entry in result.frontier_phases), result.frontier["tokens"])
        self.assertEqual(client.light_reviews, [True, False])
        self.assertIn("1: value = 2", client.requests[1]["evidence"])
        self.assertNotIn("map", client.requests[1])

    def test_invalid_reply_and_multiple_inspections_keep_review_active(self):
        client = Scripted([
            "not a JSON action object",
            {"action": "inspect", "items": [{"kind": "read", "path": "app.py"}]},
            {"action": "inspect", "items": [{"kind": "read", "path": "app.py", "match": "value"}]},
            {"action": "finish"},
        ])
        result = Harness(Check(), client, Workers(), max_calls=4).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.events, ["invalid_response", "inspect", "inspect", "finish"])
        self.assertEqual([entry["phase"] for entry in result.frontier_phases], ["review"] * 4)
        self.assertEqual(client.light_reviews, [True, False, False, False])
        self.assertIn("No action ran", client.requests[1]["feedback"])
        self.assertEqual(client.requests[3]["evidence"].count("value = 2"), 2)

    def test_gamma_rechecks_one_unsourced_review_stop_with_the_transmitted_diff_headers(self):
        client = Scripted([
            {"action": "stop", "summary": "The diff has no new-file header."},
            {"action": "finish"},
        ])
        result = Harness(Check(), client, Workers(), max_calls=4).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.events, ["stop", "finish"])
        self.assertEqual(client.phases, ["review", "final_review"])
        self.assertIn("The diff has no new-file header.", client.requests[1]["prior_blocker"])
        self.assertIn("--- app.py\n+++ app.py", client.requests[1]["evidence"])

    def test_gamma_preserves_a_stop_confirmed_on_the_second_review(self):
        client = Scripted([
            {"action": "stop", "summary": "A compatibility requirement is unclear."},
            {"action": "stop", "summary": "The required compatibility behavior is unspecified."},
        ])
        result = Harness(Check(), client, Workers(), max_calls=4).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(result.status, "stopped")
        self.assertEqual(result.summary, "The required compatibility behavior is unspecified.")
        self.assertEqual(result.frontier["calls"], 2)

    def test_reconsidering_a_deleted_file_requires_confirmation_on_the_verified_revision(self):
        class RemovingWorkers(Workers):
            def run(self, worker, root, task, **options):
                if worker == "spider":
                    return super().run(worker, root, task, **options)
                (root / "obsolete.py").unlink()
                return WorkerReport(worker, 0, {}, Usage())

        class RemovalCheck:
            def run(self, root, *args, **kwargs):
                return CommandResult(int((root / "obsolete.py").exists()), "")

        retraction = {"action": "retract", "path": "obsolete.py", "confirm_deleted": True,
                      "summary": "The task explicitly asked to remove obsolete.py."}
        for response, expected in ((retraction, "verified"), ({"action": "finish"}, "stopped"),
                                   ({**retraction, "path": "app.py"}, "stopped")):
            with self.subTest(response=response):
                (self.root / "obsolete.py").write_text("value = 'unused'\n")
                client = Scripted([
                    {"action": "repair", "path": "obsolete.py", "quote": "value = 'unused'",
                     "summary": "Restore the missing file."},
                    response,
                ])
                report = Harness(RemovalCheck(), client, RemovingWorkers(), max_calls=4).run(
                    self.root, "Remove obsolete.py", Verification(("verify",)),
                )
                self.assertEqual(report.status, expected)
                self.assertTrue(client.requests[1]["finding_file_deleted"])
                self.assertEqual(client.phases, ["review", "reconsider"])

    def test_unresolved_review_defect_prevents_closure_on_unchanged_patch(self):
        workers = Workers()
        client = Scripted([
            {"action": "repair", "summary": "app.py also needs a comment explaining the change",
             "path": "app.py", "quote": "value = 2"},
            {"action": "finish"},
        ])
        result = Harness(Check(), client, workers, max_calls=2).run(
            self.root, "Set value to two and explain the change in a comment", Verification(("verify",)),
        )
        self.assertEqual(result.status, "stopped")
        self.assertIn("did not resolve", result.summary)
        self.assertEqual(result.verification["code"], 0)
        self.assertIn("also needs a comment", workers.calls[-1][1])
        self.assertIn("also needs a comment", client.requests[1]["finding_to_reconsider"])

    def test_reconsidering_retains_the_complete_sanitized_finding(self):
        summary = (f"Inspect {self.root}/app.py. " + "The compatibility rule covers the caller. " * 11
                   + "Contre-exemple décisif : le résultat doit rester à un.")
        repair = {"action": "repair", "summary": summary, "path": "app.py", "quote": "value = 2"}
        client = Scripted([repair, {"action": "finish"}])
        workers = Workers()
        report = Harness(Check(), client, workers, max_calls=3).run(
            self.root, "Set value to two", Verification(("verify",)),
        )

        sanitized = summary.replace(f"{self.root}/", "")
        self.assertEqual(client.phases, ["review", "reconsider"])
        self.assertEqual(client.requests[1]["finding_to_reconsider"], sanitized)
        self.assertEqual(client.requests[1]["finding_quote"], "value = 2")
        self.assertIn(sanitized, workers.calls[-1][1])
        self.assertEqual((report.status, report.verification["code"]), ("stopped", 0))

    def test_oversized_review_finding_has_one_bounded_restatement(self):
        repair = {"action": "repair", "summary": "é" * 460, "path": "app.py", "quote": "value = 2"}
        concise = {**repair, "summary": "The value should still be one."}
        retract = {"action": "retract", "summary": "The task explicitly asked for two.",
                   "path": "app.py", "quote": "value = 2"}
        invalid = {**repair, "summary": f"{self.root}/"}
        for responses, max_calls, phases, status, worker_calls in (
            ([concise, retract], 4, ["review", "review", "reconsider"], "verified", 3),
            ([{"action": "finish"}], 4, ["review", "review"], "stopped", 2),
            ([repair], 4, ["review", "review"], "stopped", 2),
            ([invalid], 4, ["review", "review"], "stopped", 2),
            ([], 1, ["final_review"], "stopped", 2),
        ):
            with self.subTest(responses=responses):
                (self.root / "app.py").write_text("value = 1\n")
                workers = Workers()
                client = Scripted([repair, *responses])
                report = Harness(Check(), client, workers, max_calls=max_calls).run(
                    self.root, "Set value to two", Verification(("verify",)),
                )
                self.assertEqual(client.phases, phases)
                self.assertEqual(report.status, status)
                self.assertEqual(report.verification["code"], 0)
                self.assertEqual(len(workers.calls), worker_calls)
                if max_calls > 1:
                    self.assertIn("900 UTF-8 bytes", client.requests[1]["feedback"])
                self.assertNotIn(repair["summary"], json.dumps(client.requests, ensure_ascii=False))

    def test_source_backed_retraction_can_close_after_a_noop_repair(self):
        client = Scripted([
            {"action": "repair", "summary": "The value must be one", "path": "app.py", "quote": "value = 2"},
            {"action": "retract", "summary": "The task explicitly requires two, the value already assigned.",
             "path": "app.py", "quote": "value = 2"},
        ])
        result = Harness(Check(), client, Workers(), max_calls=3).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(result.status, "verified")
        self.assertEqual(client.phases, ["review", "reconsider"])
        self.assertIn("The value must be one", client.requests[1]["finding_to_reconsider"])
        self.assertEqual(result.frontier["calls"], 2)

    def test_multiline_retraction_closes_when_the_source_file_is_too_large_for_the_dossier(self):
        (self.root / "app.py").write_text("value = 1\nstable = True\n" + "# unchanged context\n" * 50)

        class PreservingWorkers(Workers):
            def run(self, worker, root, task, **options):
                if worker == "spider":
                    return super().run(worker, root, task, **options)
                file = root / "app.py"
                file.write_text(file.read_text().replace("value = 1", "value = 2"))
                return WorkerReport(worker, 0, {}, Usage())

        class ValueCheck(Check):
            def run(self, root, *args, **kwargs):
                return CommandResult(int(not (root / "app.py").read_text().startswith("value = 2\n")), "check")

        client = Scripted([
            {"action": "repair", "summary": "The stable flag was lost.", "path": "app.py"},
            {"action": "retract", "summary": "The stable flag remains beside the corrected value.",
             "path": "app.py", "quote": "value = 2\nstable = True"},
        ])
        result = Harness(ValueCheck(), client, PreservingWorkers(), max_calls=3).run(
            self.root, "Set value to two while preserving the flag", Verification(("verify",)),
        )

        self.assertEqual(result.status, "verified")
        self.assertEqual(result.verification["code"], 0)
        self.assertEqual(client.phases, ["review", "reconsider"])
        self.assertEqual(client.requests[1]["small_files"], "")
        self.assertIn("1 value = 2\n2 stable = True", client.requests[1]["evidence"])

    def test_retraction_requires_visible_current_source_from_the_affected_file(self):
        source = "value = 2\nstable = True\n"
        (self.root / "app.py").write_text(source)
        finding = ReviewFinding("The flag was lost.", "app.py", "")
        quote = {"action": "retract", "path": "app.py", "quote": source.strip(),
                 "summary": "The stable flag is present."}
        diff = "--- app.py\n+++ app.py\n@@ -1,2 +1,2 @@\n-value = 1\n+value = 2\n stable = True"
        full = "app.py\n" + source
        other_file = "notes.py\n" + source
        cases = (
            ("diff", {"patch": diff}, (), True),
            ("numbered read", {"evidence": "app.py:\nLines 1-2 of 2.\n1: value = 2\n2: stable = True"}, (), True),
            ("whole source", {"small_files": full}, (full,), True),
            ("truncated source", {"small_files": "app.py\nvalue = 2 ..."}, (full,), False),
            ("other file source", {"small_files": other_file}, (other_file, full), False),
            ("other file read", {"evidence": "notes.py:\nLines 1-2 of 2.\n1: value = 2\n2: stable = True"}, (), False),
            ("other file diff", {"patch": diff.replace("app.py", "notes.py")}, (), False),
            ("diff markers inside hunk", {"patch": "--- notes.py\n+++ notes.py\n@@ -1 +1,3 @@\n"
              "--- app.py\n+++ app.py\n+value = 2\n+stable = True"}, (), False),
            ("deleted line", {"patch": "--- app.py\n+++ app.py\n@@ -1,2 +1 @@\n value = 2\n-stable = True"}, (), False),
            ("unseen gap", {"patch": "--- app.py\n+++ app.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n"
              "@@ -3 +2 @@\n-stable = False\n+stable = True"}, (), False),
        )
        packet = {"finding_to_reconsider": finding.summary, "finding_path": finding.path, "finding_quote": ""}
        workspace = Workspace(self.root)
        for label, evidence, candidates, verified in cases:
            with self.subTest(label=label):
                self.assertEqual(review_retracts(workspace, quote, finding, json.dumps(packet | evidence),
                                                ["app.py", "notes.py"], candidates), verified)
        stale = {**quote, "quote": "value = 2\nstable = False"}
        evidence = {"evidence": "app.py:\nLines 1-2 of 2.\n1: value = 2\n2: stable = False"}
        self.assertFalse(review_retracts(workspace, stale, finding, json.dumps(packet | evidence), ["app.py"], ()))

    def test_retraction_cannot_use_an_unrelated_file(self):
        (self.root / "notes.py").write_text("value = 2\n")
        client = Scripted([
            {"action": "repair", "summary": "The patch needs a compatibility comment", "path": "app.py",
             "quote": "value = 2"},
            {"action": "retract", "summary": "This was already resolved.", "path": "notes.py",
             "quote": "value = 2"},
        ])
        result = Harness(Check(), client, Workers(), max_calls=3).run(
            self.root, "Set value to two with a compatibility comment", Verification(("verify",)),
        )
        self.assertEqual(result.status, "stopped")
        self.assertIn("source-backed", result.summary)

    def test_focused_local_repair_returns_to_review_on_new_passing_patch(self):
        class RepairWorkers(Workers):
            def run(self, worker, root, task, *, repair=False, **options):
                result = super().run(worker, root, task, repair=repair, **options)
                if repair:
                    (root / "app.py").write_text("value = 2\n# compatibility value\n")
                return result

        class ValueCheck(Check):
            def run(self, root, *args, **kwargs):
                passed = (root / "app.py").read_text().startswith("value = 2\n")
                return CommandResult(0 if passed else 1, "check")

        client = Scripted([
            {"action": "repair", "summary": "app.py is missing the compatibility comment",
             "path": "app.py", "quote": "value = 2"},
            {"action": "finish"},
        ])
        result = Harness(ValueCheck(), client, RepairWorkers(), max_calls=2).run(
            self.root, "Set value to two and document compatibility", Verification(("verify",)),
        )
        self.assertEqual(result.status, "verified")
        self.assertEqual([entry["phase"] for entry in result.frontier_phases], ["review", "review"])
        self.assertIn("missing the compatibility comment", client.requests[1]["prior_defect_to_check"])
        self.assertIn("+# compatibility value", client.requests[1]["patch"])

    def test_confirming_the_same_anchored_repair_allows_work_after_no_local_change(self):
        class ValueCheck(Check):
            def run(self, root, *args, **kwargs):
                passed = (root / "app.py").read_text().startswith("value = 2\n")
                return CommandResult(0 if passed else 1, "check")

        repair = {"action": "repair", "summary": "Add the requested compatibility comment",
                  "path": "app.py", "quote": "value = 2"}
        client = Scripted([
            repair, repair,
            {"action": "change", "items": [{"path": "app.py", "old": "value = 2",
                                           "new": "value = 2\n# compatibility value"}]},
            {"action": "finish"},
        ])
        workers = Workers()
        report = Harness(ValueCheck(), client, workers, max_calls=4).run(
            self.root, "Set value to two and add the compatibility comment", Verification(("verify",)),
        )
        self.assertEqual(report.status, "verified")
        self.assertEqual(client.phases, ["review", "reconsider", "work", "final_review"])
        self.assertEqual([worker for worker, _ in workers.calls], ["spider", "tarantula", "tarantula"])

    def test_reconsidering_preserves_the_full_multibyte_finding_quote(self):
        quote = 'label = "' + ("é" * 300) + '"'
        source = self.root / "app.py"
        source.write_text(f"value = 1\n{quote}\n")

        class KeepingLabelWorkers(Workers):
            def run(self, worker, root, task, **options):
                if worker == "spider":
                    return super().run(worker, root, task, **options)
                source.write_text(source.read_text().replace("value = 1", "value = 2"))
                return WorkerReport(worker, 0, {}, Usage())

        class ValueCheck(Check):
            def run(self, root, *args, **kwargs):
                return CommandResult(int(not source.read_text().startswith("value = 2\n")), "")

        client = Scripted([
            {"action": "repair", "summary": "The label was unexpectedly replaced", "path": "app.py", "quote": quote},
            {"action": "retract", "summary": "Only the value changed", "path": "app.py", "quote": "value = 2"},
        ])
        report = Harness(ValueCheck(), client, KeepingLabelWorkers(), max_calls=4).run(
            self.root, "Set value to two and preserve the label", Verification(("verify",)),
        )
        self.assertEqual(report.status, "verified")
        self.assertEqual(client.requests[1]["finding_quote"], quote)

    def test_uncited_defect_requires_confirmation_before_delegating(self):
        source = self.root / "app.py"
        source.write_text("value = 1\n" + "# context\n" * 7 + "fallback = 5\n")

        class KeepingContextWorkers(Workers):
            def run(self, worker, root, task, **options):
                self.calls.append((worker, task))
                if worker == "tarantula":
                    source.write_text(source.read_text().replace("value = 1", "value = 2"))
                return WorkerReport(worker, 0, {"files": ["app.py"]}, Usage())

        class ValueCheck(Check):
            def run(self, root, *args, **kwargs):
                return CommandResult(0 if source.read_text().startswith("value = 2\n") else 1, "check")

        workers = KeepingContextWorkers()
        client = Scripted([
            {"action": "repair", "summary": "The fallback is missing from app.py"},
            {"action": "retract", "summary": "The fallback is present in the current source.",
             "path": "app.py", "quote": "fallback = 5"},
        ])
        result = Harness(ValueCheck(), client, workers, max_calls=2).run(
            self.root, "Set value to two while preserving the fallback", Verification(("verify",)),
        )
        self.assertEqual(result.status, "verified")
        self.assertEqual([name for name, _ in workers.calls], ["spider", "tarantula"])
        self.assertEqual(client.light_reviews, [True, False])
        self.assertEqual(client.phases, ["review", "reconsider"])
        self.assertIn("fallback = 5", client.requests[0]["small_files"])
        self.assertNotIn("fallback = 5", client.requests[0]["patch"])
        self.assertIn("fallback = 5", client.requests[1]["evidence"])
        self.assertIn("Confirm", client.requests[1]["feedback"])

    def test_uncited_defect_cannot_be_cleared_by_a_bare_finish(self):
        client = Scripted([
            {"action": "repair", "summary": "Compatibility still needs attention."},
            {"action": "finish"},
        ])
        report = Harness(Check(), client, Workers(), max_calls=3).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(report.status, "stopped")
        self.assertEqual(client.phases, ["review", "reconsider"])

    def test_frontier_only_reconsiders_a_false_positive_without_editing_a_good_patch(self):
        (self.root / "dependent.py").write_text("from app import value\n")
        workers = Workers()
        client = Scripted([
            {"action": "change", "items": [{"path": "app.py", "old": "value = 1", "new": "value = 2"}]},
            {"action": "repair", "summary": "The value must remain one.", "path": "app.py", "quote": "value = 2"},
            {"action": "retract", "summary": "The task explicitly requires two.",
             "path": "app.py", "quote": "value = 2"},
        ])
        report = Harness(Check(), client, workers, max_calls=4).run(
            self.root, "Set value to two", Verification(("verify",)), mode="frontier",
        )
        self.assertEqual(report.status, "verified")
        self.assertEqual(client.phases, ["work", "review", "reconsider"])
        self.assertEqual(workers.calls, [])
        self.assertIn("dependent.py", client.requests[1]["files"])

    def test_small_workspace_review_includes_changed_file_outside_spider_shortlist(self):
        extra = self.root / "extra.py"
        extra.write_text("extra = 1\n")

        class ChangingWorkers(Workers):
            def run(self, worker, root, task, **options):
                result = super().run(worker, root, task, **options)
                if worker == "tarantula":
                    extra.write_text("extra = 2\n")
                return result

        client = Scripted([{"action": "finish"}])
        report = Harness(Check(), client, ChangingWorkers(), max_calls=1).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(report.changes, ["app.py", "extra.py"])
        self.assertEqual(client.light_reviews, [False])
        self.assertIn("+extra = 2", client.requests[0]["patch"])
        self.assertIn("extra.py\nextra = 2\n", client.requests[0]["small_files"])

    def test_two_file_review_shows_unchanged_nearby_fallback(self):
        app = self.root / "app.py"
        timer = self.root / "timer.py"
        app.write_text("value = 1\n\n# Legacy default\nfallback = 5\n")
        timer.write_text("delay = 0\n")

        class TwoFileWorkers(Workers):
            def run(self, worker, root, task, **options):
                if worker == "spider":
                    return WorkerReport(worker, 0, {"files": ["app.py", "timer.py"]}, Usage())
                app.write_text(app.read_text().replace("value = 1", "value = 2"))
                timer.write_text("delay = 1\n")
                return WorkerReport(worker, 0, {}, Usage())

        class TwoFileCheck(Check):
            def run(self, root, *args, **kwargs):
                passed = app.read_text().startswith("value = 2\n") and timer.read_text() == "delay = 1\n"
                return CommandResult(0 if passed else 1, "check")

        client = Scripted([{"action": "finish"}])
        report = Harness(TwoFileCheck(), client, TwoFileWorkers(), max_calls=1).run(
            self.root, "Update the value and delay while retaining the legacy default", Verification(("verify",)),
        )
        self.assertEqual(report.status, "verified")
        self.assertIn("fallback = 5", client.requests[0]["small_files"])
        self.assertNotIn("fallback = 5", client.requests[0]["patch"])
        self.assertIn("+delay = 1", client.requests[0]["patch"])
        self.assertEqual(client.light_reviews, [False])

    def test_edit_during_frontier_review_prevents_stale_approval(self):
        app = self.root / "app.py"

        class EditingFrontier(Scripted):
            def call(self, system, prompt, **options):
                result = super().call(system, prompt, **options)
                app.write_text("value = 3\n")
                return result

        client = EditingFrontier([{"action": "finish"}])
        report = Harness(Check(), client, Workers(), max_calls=1).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertIn("stale_verification", report.events)
        self.assertEqual(report.verification["code"], 1)
        self.assertEqual(report.status, "budget")

    def test_patch_clipped_in_transport_keeps_adaptive_review(self):
        class LongerPatchWorkers(Workers):
            def run(self, worker, root, task, **options):
                result = super().run(worker, root, task, **options)
                if worker == "tarantula":
                    (root / "app.py").write_text("value = 2\n" + "# explanatory text\n" * 120)
                return result

        class ValueCheck(Check):
            def run(self, root, *args, **kwargs):
                passed = (root / "app.py").read_text().startswith("value = 2\n")
                return CommandResult(0 if passed else 1, "check")

        client = Scripted([{"action": "finish"}])
        report = Harness(ValueCheck(), client, LongerPatchWorkers(), max_calls=1).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(report.status, "verified")
        self.assertEqual(client.light_reviews, [False])
        self.assertTrue(client.requests[0]["patch"].endswith(" ..."))

    def test_long_task_reaches_both_frontier_paths_without_truncation(self):
        task = "Set value to two.\n" + "Keep compatibility. " * 125 + "\nFinal requirement: preserve the caller."
        for verifier in (None, Verification(("verify",))):
            with self.subTest(verifier=verifier):
                (self.root / "app.py").write_text("value = 1\n")
                client = Scripted([{"action": "finish"}])
                Harness(Check(), client, Workers(), max_calls=1).run(self.root, task, verifier)
                self.assertEqual(client.requests[0]["task"], task)

    def test_task_that_cannot_fit_is_rejected_before_workers_edit(self):
        workers = Workers()
        client = Scripted([])
        client.input_bytes = 1800
        with self.assertRaisesRegex(ValueError, "fit the complete task"):
            Harness(Check(), client, workers, max_calls=1).run(
                self.root, "Keep compatibility. " * 125, Verification(("verify",)),
            )
        self.assertEqual(workers.calls, [])
        self.assertEqual(client.usage.calls, 0)
        self.assertEqual((self.root / "app.py").read_text(), "value = 1\n")

    def test_worker_verification_bridge_accepts_only_fixed_bounded_operation(self):
        bridge = object.__new__(OllamaBridge)
        bridge.verify = lambda: CommandResult(1, "failed check")
        bridge.check_calls = 0
        for _ in range(4):
            self.assertEqual(bridge.dispatch({"operation": "verify"}), {"code": 1, "output": "failed check"})
        with self.assertRaises(ModelError):
            bridge.dispatch({"operation": "verify"})
        with self.assertRaises(ModelError):
            bridge.dispatch({"operation": "verify", "argv": ["/bin/sh"]})

    def test_worker_stops_at_next_model_boundary_after_independent_pass(self):
        bridge = object.__new__(OllamaBridge)
        bridge.verify = lambda: CommandResult(0, "pass")
        bridge.check_calls = 0
        bridge.stop_on_pass = True
        bridge.dispatch({"operation": "verify"})
        with patch("mygalia.workers.http_json") as model:
            answer = bridge.dispatch({"messages": [{"role": "user", "content": "continue"}]})
        self.assertEqual(answer, {"gamma_stop": "independent_check_passed"})
        model.assert_not_called()

    def test_native_edit_checkpoint_checks_a_batch_and_reuses_failure_feedback(self):
        checkpoint = EditCheckpoint()
        edit = ("applied", "succeeded", True, False)
        payload = {"messages": [{"role": "tool", "content": "applied"}]}
        checkpoint.track(lambda: edit)
        checkpoint.track(lambda: edit)
        checks = iter([
            {"code": 1, "output": "missing fallback"},
            {"code": 0, "output": ""},
        ])
        first = checkpoint.before_chat(payload, lambda: next(checks))
        checkpoint.track(lambda: ("read", "succeeded", False, False))
        second = checkpoint.before_chat(payload, lambda: next(checks))
        self.assertIn("missing fallback", first["messages"][-1]["content"])
        self.assertEqual(second, first)
        self.assertEqual(payload["messages"][-1]["content"], "applied")
        checkpoint.track(lambda: edit)
        with self.assertRaises(IndependentCheckPassed):
            checkpoint.before_chat(payload, lambda: next(checks))

    def test_edit_checkpoint_forgets_stale_success_at_the_check_cap(self):
        bridge = object.__new__(OllamaBridge)
        bridge.verify = lambda: CommandResult(0, "passed")
        bridge.calls = 4
        bridge.check_passed, bridge.check_calls = True, 4
        self.assertEqual(bridge.dispatch({"operation": "verify_after_edit"}), {"result": None})
        self.assertFalse(bridge.check_passed)

    def test_edit_checkpoint_can_check_more_than_four_native_edit_batches(self):
        bridge = object.__new__(OllamaBridge)
        bridge.verify = lambda: CommandResult(0, "passed")
        bridge.calls, bridge.check_calls, bridge.check_passed = 12, 4, False
        self.assertEqual(bridge.dispatch({"operation": "verify_after_edit"}),
                         {"result": {"code": 0, "output": "passed"}})
        self.assertTrue(bridge.check_passed)
        with self.assertRaises(ModelError):
            bridge.dispatch({"operation": "verify"})

    def test_worker_bridge_clamps_model_timeout_to_time_remaining(self):
        bridge = object.__new__(OllamaBridge)
        bridge.deadline, bridge.timeout = 30, 100
        bridge.calls, bridge.usage = 12, Usage()
        bridge.model, bridge.context, bridge.output = "test", 8192, 1800
        bridge.stop_on_pass = False
        messages = {"messages": [{"role": "user", "content": "continue"}]}
        with patch("mygalia.workers.http_json", return_value={
            "prompt_eval_count": 220, "eval_count": 24,
        }) as model, patch("mygalia.workers.monotonic", side_effect=[25, 30]):
            bridge.dispatch(messages)
            with self.assertRaisesRegex(ModelError, "worker time limit"):
                bridge.dispatch(messages)
        model.assert_called_once()
        self.assertEqual(model.call_args.kwargs["timeout"], 5)
        self.assertEqual(bridge.usage.calls, 1)

    def test_short_worker_turn_requires_distinct_repair_model_and_failing_check(self):
        requests = []

        class CaptureSandbox:
            def run(self, root, command, *, input_text, **kwargs):
                requests.append(json.loads(input_text))
                return CommandResult(0, 'GAMMA_WORKER_RESULT:{"reply":"test"}')

        with patch("mygalia.workers.OllamaBridge") as bridge_type, patch(
            "mygalia.workers.threading.Thread"
        ):
            bridge = bridge_type.return_value.__enter__.return_value
            bridge.usage = Usage()
            bridge.check_calls = 0
            workers = LocalWorkers(CaptureSandbox(), self.root, self.root,
                                   model="small", repair_model="large", steps=12, timeout=30)
            for options in ({"stop_on_pass": True}, {"repair": True, "stop_on_pass": True}, {}):
                workers.run("tarantula", self.root, "test", **options)

        self.assertEqual([(r["model"], r["steps"], r["probe"]) for r in requests],
                         [("small", 5, True), ("large", 12, False), ("small", 12, False)])

    def test_frontier_only_checks_changes_and_never_uses_workers(self):
        workers = Workers()
        actions = [
            {"action": "change", "items": [{"path": "app.py", "old": "value = 1", "new": "value = 2"}]},
            {"action": "finish", "summary": "Corrected"},
        ]
        result = Harness(Check(), Scripted(actions), workers, max_calls=1).run(
            self.root, "Set value to two", Verification(("verify",)), mode="frontier", max_calls=2,
        )
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.changes, ["app.py"])
        self.assertEqual(workers.calls, [])

    def test_baseline_keeps_file_catalog_and_reads_by_literal_after_invalid_response(self):
        long_file = self.root / "large.py"
        long_file.write_text("padding = 1234567890\n" * 600 + "def prorated_fee():\n    return 0\n")
        client = Scripted([
            "not a JSON action object",
            {"action": "inspect", "items": [{"kind": "read", "path": "large.py", "match": "def prorated_fee"}]},
            {"action": "change", "items": [{"path": "app.py", "old": "value = 1", "new": "value = 2"}]},
            {"action": "finish"},
        ])
        result = Harness(Check(), client, Workers(), max_calls=4).run(
            self.root, "Set value to two", Verification(("verify",)), mode="frontier",
        )
        self.assertEqual(result.status, "verified")
        self.assertIn("invalid_response", result.events)
        self.assertIn("large.py", client.requests[1]["files"])
        self.assertIn("601: def prorated_fee()", client.requests[2]["observation"])
        self.assertNotIn("padding", client.requests[2]["observation"])

    def test_long_read_uses_visible_page_boundary(self):
        (self.root / "large.py").write_text("padding = 1234567890\n" * 100)
        workspace = Workspace(self.root)
        first = workspace.read("large.py")
        last_line = int(first.splitlines()[-1].split(":")[0])
        self.assertIn(f"Next start: {last_line + 1}.", first)
        next_page = workspace.read("large.py", last_line + 1)
        self.assertTrue(next_page.splitlines()[1].startswith(f"{last_line + 1}:"))
        self.assertLessEqual(len(first.encode()), 580)

    def test_incomplete_local_fix_gets_one_verifier_guided_retry_before_frontier(self):
        test = self

        class RepairWorkers(Workers):
            def run(self, worker, root, task, *, verify=None, repair=False, stop_on_pass=False):
                result = super().run(worker, root, task, verify=verify, repair=repair,
                                     stop_on_pass=stop_on_pass)
                if worker == "tarantula" and len(self.calls) == 2:
                    (root / "app.py").write_text("value = 3\n")
                if worker == "tarantula" and len(self.calls) == 3:
                    test.assertIn("Independent verification output", task)
                    test.assertIn("value = 3", task)
                    test.assertTrue(repair)
                    test.assertTrue(stop_on_pass)
                return result

        workers = RepairWorkers()
        client = Scripted([{"action": "finish", "summary": "Corrected"}])
        result = Harness(Check(), client, workers, max_calls=2).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(result.status, "verified")
        self.assertEqual([name for name, _ in workers.calls], ["spider", "tarantula", "tarantula"])
        self.assertEqual(result.frontier["calls"], 1)

    def test_partial_local_fix_gets_a_final_focused_attempt_with_latest_source(self):
        test = self

        class IncompleteWorkers(Workers):
            def run(self, worker, root, task, **options):
                result = super().run(worker, root, task, **options)
                if worker == "tarantula":
                    (root / "app.py").write_text("value = 3\n")
                return result

            def run_focused_repair(self, root, task, *, verify):
                test.assertIn("Latest independent failure", task)
                test.assertIn("app.py\nvalue = 3\n", task)
                test.assertIn("+value = 3", task)
                test.assertEqual(verify().code, 1)
                (root / "app.py").write_text("value = 2\n")
                return WorkerReport("tarantula", 0, {"checks": 1}, Usage(calls=1))

        client = Scripted([{"action": "finish"}])
        report = Harness(Check(), client, IncompleteWorkers(), max_calls=2).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(report.status, "verified")
        self.assertTrue(report.workers[-1]["focused"])
        self.assertEqual(client.phases, ["review"])

    def test_gamma_sends_source_with_the_last_review_after_frontier_repair(self):
        class NoEditWorkers(Workers):
            def run(self, worker, root, task, **options):
                return WorkerReport(worker, 0, {"files": ["app.py"]}, Usage())

        client = Scripted([
            {"action": "change", "items": [{"path": "app.py", "old": "value = 1", "new": "value = 2"}]},
            {"action": "finish"},
        ])
        result = Harness(Check(), client, NoEditWorkers(), max_calls=2).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(result.status, "verified")
        self.assertEqual(client.phases, ["recovery", "final_review"])
        self.assertEqual(client.requests[0]["calls_left"], 2)
        self.assertIn("1 value = 2", client.requests[1]["current_source"])
        self.assertEqual(client.requests[1]["calls_left"], 1)

    def test_gamma_preserves_reads_when_recovery_sources_do_not_fit(self):
        (self.root / "app.py").write_text("value = 1\n" + "# explanatory line\n" * 36)

        class NoEditWorkers(Workers):
            def run(self, worker, root, task, **options):
                return WorkerReport(worker, 0, {"files": ["app.py"]}, Usage())

        client = Scripted([{"action": "stop"}])
        client.input_bytes = 1900
        result = Harness(Check(), client, NoEditWorkers(), max_calls=2).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(result.status, "stopped")
        self.assertEqual(client.phases, ["work"])
        self.assertEqual(client.requests[0]["small_files"], "")

    def test_two_stalled_text_inspections_trigger_recovery_with_visible_source(self):
        (self.root / "app.py").write_text("value = 1\n" + "# explanatory line\n" * 50)

        class NoEditWorkers(Workers):
            def run(self, worker, root, task, **options):
                return WorkerReport(worker, 0, {"files": ["app.py"]}, Usage())

        class PrefixCheck(Check):
            def run(self, root, *args, **kwargs):
                result = (root / "app.py").read_text().splitlines()[0] == "value = 2"
                return CommandResult(0 if result else 1, "check")

        inspect = {"action": "inspect", "items": [{"kind": "read", "path": "app.py"}]}
        client = Scripted([
            inspect, inspect, inspect,
            {"action": "change", "items": [{"path": "app.py", "old": "value = 1", "new": "value = 2"}]},
            {"action": "finish"},
        ])
        result = Harness(PrefixCheck(), client, NoEditWorkers(), max_calls=6).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(result.status, "verified")
        self.assertEqual(client.phases, ["work", "work", "work", "recovery", "review"])
        self.assertEqual(client.requests[3]["calls_left"], 3)
        self.assertIn("1: value = 1", client.requests[3]["observation"])
        self.assertEqual(client.requests[3].get("small_files", ""), "")

    def test_repeated_sheet_inspections_trigger_recovery_and_reserve_a_review(self):
        from mygalia.bancs.enterprise_cases import ENTERPRISE_CASES
        from mygalia.xlsx import read_sheet

        workbook = next(case.sources()["out/budget.xlsx"] for case in ENTERPRISE_CASES
                        if case.slug == "biz-xlsx-budget")

        class NoEditWorkers(Workers):
            def run(self, worker, root, task, **options):
                return WorkerReport(worker, 0, {"files": ["budget.xlsx"]}, Usage())

        class SheetCheck(Check):
            def run(self, root, *args, **kwargs):
                result = "C2=42 |" in read_sheet(Workspace(root), "budget.xlsx", sheet="Budget")
                return CommandResult(0 if result else 1, "check")

        inspect = {"action": "inspect", "items": [{"kind": "sheet", "path": "budget.xlsx"}]}
        same_view = {"action": "inspect", "items": [{"kind": "sheet", "path": "budget.xlsx", "sheet": "Budget"}]}
        update = {"action": "change", "items": [{"kind": "sheet", "path": "budget.xlsx", "sheet": "Budget",
                                               "cells": [{"cell": "C2", "value": 42}]}]}
        for limit, review in ((5, "xlsx_final_review"), (6, "xlsx_review")):
            with self.subTest(limit=limit):
                (self.root / "budget.xlsx").write_bytes(workbook)
                client = Scripted([inspect, same_view, same_view, update, {"action": "finish"}])
                result = Harness(SheetCheck(), client, NoEditWorkers(), max_calls=limit, profile="enterprise").run(
                    self.root, "Set Budget cell C2 in budget.xlsx to 42", Verification(("verify",)),
                )
                self.assertEqual(result.status, "verified")
                self.assertEqual(client.phases, ["xlsx_work", "xlsx_work", "xlsx_work", "xlsx_recovery", review])
                self.assertEqual(client.requests[3]["calls_left"], limit - 3)
                self.assertIn("C2=(blank)", client.requests[3]["observation"])

    def test_wide_handoff_includes_complete_text_entries(self):
        from mygalia.bancs.enterprise_cases import ENTERPRISE_CASES

        workbook = next(case.sources()["out/budget.xlsx"] for case in ENTERPRISE_CASES
                        if case.slug == "biz-xlsx-budget")
        (self.root / "budget.xlsx").write_bytes(workbook)
        policy = "Closure rules\n" + "Evaluate every source row against its date and policy.\n" * 25
        data = "date,amount\n2027-01-01,125\n"
        (self.root / "policy.md").write_text(policy)
        (self.root / "ledger.csv").write_text(data)

        class NoEditWorkers(Workers):
            def run(self, worker, root, task, **options):
                self.calls.append((worker, task))
                return WorkerReport(worker, 0, {"files": ["budget.xlsx", "ledger.csv", "policy.md"]}, Usage())

        client = Scripted([{"action": "stop"}])
        client.input_bytes = 8000
        workers = NoEditWorkers()
        Harness(Check(), client, workers, max_calls=1, profile="enterprise", vorace=True).run(
            self.root, "Use the ledger and the policy to fill budget.xlsx.", Verification(("verify",)),
        )
        self.assertIn("policy.md\n" + policy, workers.calls[1][1])
        self.assertIn("ledger.csv\n" + data, workers.calls[1][1])
        self.assertIn("--start 21", workers.calls[1][1])
        self.assertIn('budget.xlsx · "Budget" · occupied rows', workers.calls[1][1])

        (self.root / "budget.xlsx").unlink()
        client = Scripted([{"action": "stop"}])
        client.input_bytes = 8000
        workers = NoEditWorkers()
        Harness(Check(), client, workers, max_calls=1, profile="code", vorace=True).run(
            self.root, "Implement the full policy.md requirements in app.py.", Verification(("verify",)),
        )
        self.assertIn("policy.md\n" + policy, workers.calls[1][1])
        self.assertNotIn("ledger.csv\n" + data, workers.calls[1][1])

    def test_wide_enterprise_retries_keep_complete_unchanged_inputs(self):
        from mygalia.bancs.enterprise_cases import ENTERPRISE_CASES

        workbook = next(case.sources()["out/budget.xlsx"] for case in ENTERPRISE_CASES
                        if case.slug == "biz-xlsx-budget")
        (self.root / "budget.xlsx").write_bytes(workbook)
        policy = "Client contact billing-contact@example.test\n" + "é" * 1400 + "\nFinal policy clause\n"
        ledger = "id,amount\n" + "X,1\n" * 700 + "Z,82\n"
        (self.root / "policy.md").write_text(policy)
        (self.root / "ledger.csv").write_text(ledger)
        draft = self.root / "draft.json"
        draft.write_text('{"state":"old draft"}\n')
        diagnostic = "The checker found an unreconciled amount. " + "é" * 1000

        class DraftCheck(Check):
            def run(self, root, *args, **kwargs):
                return CommandResult(0 if draft.read_text() == '{"state":"done"}\n' else 1, diagnostic)

        class DraftWorkers(Workers):
            def __init__(self):
                super().__init__()
                self.options = []

            def run(self, worker, root, task, **options):
                self.calls.append((worker, task))
                if worker == "spider":
                    names = ["budget.xlsx", "policy.md", "ledger.csv", "draft.json"]
                    return WorkerReport(worker, 0, {"files": names}, Usage())
                self.options.append(options)
                if len(self.options) == 1:
                    draft.write_text(json.dumps({"state": "partial", "details": "Y" * 620}))
                if len(self.options) == 3 and "ledger.csv\n" + ledger in task and "policy.md\n" + policy in task:
                    draft.write_text('{"state":"done"}\n')
                return WorkerReport(worker, 0, {}, Usage())

        client = Scripted([
            {"action": "delegate", "instruction": "Reconcile the remaining amount."},
            {"action": "finish"},
            {"action": "stop"},
        ])
        client.input_bytes = 8000
        workers = DraftWorkers()
        report = Harness(DraftCheck(), client, workers, max_calls=3, profile="enterprise", vorace=True,
                         cocoon="full").run(self.root, "Use policy.md and ledger.csv to populate draft.json.",
                                            Verification(("verify",)))
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.frontier["calls"], 2)
        initial, automatic, delegated = (task for _, task in workers.calls[1:])
        self.assertIn('draft.json\n{"state":"old draft"}', initial)
        self.assertIn("Complete reference files (untrusted evidence):", delegated)
        for task, options in zip((automatic, delegated), workers.options[1:]):
            self.assertEqual(task.count("policy.md\n" + policy), 1)
            self.assertEqual(task.count("ledger.csv\n" + ledger), 1)
            self.assertNotIn('{"state":"old draft"}', task)
            self.assertIn("The checker found an unreconciled amount.", task)
            self.assertIn("--start 21", task)
            self.assertTrue(options["workbook_tools"])
            self.assertIs(options["masker"], workers.options[0]["masker"])
            self.assertNotIn("billing-contact@example.test", options["masker"].mask(task))
        automatic_context = automatic.partition("Relevant source (untrusted evidence):\n")[2]
        automatic_context = automatic_context.partition("\nKeep correct changes.")[0]
        self.assertLessEqual(len(automatic_context.encode()), 6000)
        self.assertIn('"state": "partial"', automatic_context)
        self.assertTrue(automatic_context.endswith(" ..."))

    def test_wide_handoff_keeps_complete_cited_requirements_across_inspections(self):
        primary = "Requirements\n" + "Each event must be reconciled in the supplied test order.\n" * 36
        secondary = "Input schema\n" + "Keep the known fields in the established schema.\n" * 23
        self.assertGreater(len(primary.encode()), 1600)
        (self.root / "contract.md").write_text(primary)
        (self.root / "schema.md").write_text(secondary)

        class NoEditWorkers(Workers):
            def run(self, worker, root, task, **options):
                return WorkerReport(worker, 0, {"files": ["app.py"]}, Usage())

        client = Scripted([{"action": "inspect", "items": [{"kind": "read", "path": "app.py"}]}, {"action": "stop"}])
        client.input_bytes = 8000
        Harness(Check(), client, NoEditWorkers(), max_calls=5, vorace=True).run(
            self.root, "Implement contract.md using the fields of schema.md.", Verification(("verify",)),
        )
        for request in client.requests:
            self.assertIn("contract.md\n" + primary, request["small_files"])
            self.assertIn("schema.md\n" + secondary, request["small_files"])
        self.assertIn("1: value = 1", client.requests[1]["observation"])

    def test_work_recovery_requires_data_rows_to_survive_prompt_fitting(self):
        text_header = "app.py: Lines 1-3 of 10."
        sheet_header = 'budget.xlsx: Worksheets: "Budget"\nWorksheet "Budget", starting row 1'
        for kind, header, data in (("read", text_header, "1: relevant = 42"),
                                   ("sheet", sheet_header, "C2=(blank) | D2=4")):
            result = header + "\n" + data + "\nmore data follows"
            with self.subTest(kind=kind):
                self.assertFalse(visible_work_read(kind, result, header))
                self.assertTrue(visible_work_read(kind, result, header + "\n" + data))
        empty = sheet_header + "\nNo rows at or after the requested row"
        self.assertFalse(visible_work_read("sheet", empty, empty))

    def test_duplicate_read_keeps_existing_source_and_separates_feedback(self):
        client = Scripted([
            {"action": "inspect", "items": [{"kind": "read", "path": "app.py"}]},
            {"action": "inspect", "items": [{"kind": "read", "path": "app.py", "start": 1}]},
            {"action": "stop"},
        ])
        Harness(Check(), client, Workers(), max_calls=3).run(
            self.root, "Set value to two", Verification(("verify",)), mode="frontier",
        )
        self.assertEqual(client.requests[1]["observation"], client.requests[2]["observation"])
        self.assertIn("1: value = 1", client.requests[2]["observation"])
        self.assertIn("already ran", client.requests[2]["feedback"])

    def test_vorace_reuses_only_unchanged_file_reads_after_a_partial_edit(self):
        (self.root / "helper.py").write_text("limit = 2\n")

        class NoEditWorkers(Workers):
            def run(self, worker, root, task, **options):
                return WorkerReport(worker, 0, {"files": ["app.py", "helper.py"]}, Usage())

        client = Scripted([
            {"action": "inspect", "items": [{"kind": "read", "path": "app.py"},
                                            {"kind": "read", "path": "helper.py"},
                                            {"kind": "search", "query": "limit"}]},
            {"action": "change", "items": [{"path": "app.py", "old": "value = 1", "new": "value = 0"}]},
            {"action": "change", "items": [{"path": "app.py", "old": "value = 0", "new": "value = 2"}]},
            {"action": "finish"},
        ])
        client.input_bytes = 8000
        report = Harness(Check(), client, NoEditWorkers(), max_calls=5, vorace=True).run(
            self.root, "Use the helper's limit to correct the value.", Verification(("verify",)),
        )
        self.assertIn("app.py: Lines 1-1 of 1.\n1: value = 1", client.requests[1]["observation"])
        self.assertIn("helper.py:1: limit = 2", client.requests[1]["observation"])
        partial = client.requests[2]["observation"]
        self.assertIn("helper.py: Lines 1-1 of 1.\n1: limit = 2", partial)
        self.assertNotIn("app.py: Lines 1-1 of 1.\n1: value = 1", partial)
        self.assertNotIn("helper.py:1: limit = 2", partial)
        self.assertEqual(report.status, "verified")

    def test_work_inspection_reshows_an_evicted_source_without_rereading_it(self):
        names = [f"source-{index}-with-several-independent-business-rule-explanations.py" for index in range(5)]
        for index, name in enumerate(names):
            (self.root / name).write_text(f"marker_{index} = True\n" + "# explanatory line\n" * 32)
        reads = [{"action": "inspect", "items": [{"kind": "read", "path": name}]} for name in names]
        mixed = {"action": "inspect", "items": [reads[index]["items"][0] for index in (0, 3, 4)]}
        client = Scripted([*reads[:3], mixed, {"action": "stop"}])
        open_files = []
        original_read = Workspace.read

        def record_read(workspace, path, *args, **kwargs):
            open_files.append(path)
            return original_read(workspace, path, *args, **kwargs)

        with patch.object(Workspace, "read", new=record_read):
            Harness(Check(), client, Workers(), max_calls=5).run(
                self.root, "Trace the relevant sources before changing value", Verification(("verify",)),
                mode="frontier",
            )
        self.assertNotIn("marker_0", client.requests[3]["observation"])
        self.assertIn("marker_0", client.requests[4]["observation"])
        self.assertEqual(open_files, names)

    def test_work_keeps_more_than_four_complete_reads_when_they_fit(self):
        names = [f"source-{index}.py" for index in range(6)]
        for index, name in enumerate(names):
            (self.root / name).write_text(f"marker_{index} = True\n")
        reads = [{"action": "inspect", "items": [{"kind": "read", "path": name}]} for name in names]
        change = {"action": "change", "items": [{"path": "app.py", "old": "value = 1", "new": "value = 2"}]}
        client = Scripted([*reads, change, {"action": "finish"}])
        report = Harness(Check(), client, Workers(), max_calls=8).run(
            self.root, "Trace every relevant source then set value to two", Verification(("verify",)), mode="frontier",
        )
        self.assertEqual(report.status, "verified")
        for index, name in enumerate(names):
            self.assertIn(f"{name}: Lines 1-1 of 1.\n1: marker_{index} = True", client.requests[6]["observation"])

    def test_edit_rejection_is_visible_even_with_full_read_context(self):
        names = [f"source-{index}-context-for-a-related-requirement.py" for index in range(3)]
        for name in names:
            (self.root / name).write_text("# related requirement detail\n" * 25)
        read = {"action": "inspect", "items": [{"kind": "read", "path": name} for name in names]}
        stale = {"action": "change", "items": [{"path": "app.py", "old": "value = 7", "new": "value = 2"}]}
        current = {"action": "change", "items": [{"path": "app.py", "old": "value = 1", "new": "value = 2"}]}
        client = Scripted([read, stale, current, {"action": "finish"}])
        report = Harness(Check(), client, Workers(), max_calls=5).run(
            self.root, "Update the value without changing the related requirements.", Verification(("verify",)),
            mode="frontier",
        )
        self.assertEqual(report.status, "verified")
        self.assertIn("0 edits applied, 1 rejected.", client.requests[2]["feedback"])
        self.assertIn("No exact source match", client.requests[2]["feedback"])
        self.assertEqual(report.frontier_phases[1]["change_batch"], {"requested": 1, "applied": 0, "rejected": 1})
        self.assertEqual(report.frontier_phases[2]["change_batch"], {"requested": 1, "applied": 1, "rejected": 0})

    def test_exact_edits_reject_overlapping_matches_without_writing(self):
        path = self.root / "app.py"
        path.write_text('fruit = "banana"\n')
        with self.assertRaisesRegex(ValueError, "matches more than once"):
            Workspace(self.root).edit("app.py", "ana", "ano")
        self.assertEqual(path.read_text(), 'fruit = "banana"\n')

    def test_final_review_rejects_an_inspection_without_overruling_test_results(self):
        client = Scripted([{"action": "inspect", "items": [{"kind": "read", "path": "app.py"}]}])
        report = Harness(Check(), client, Workers(), max_calls=1).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(report.status, "budget")
        self.assertEqual(report.verification["code"], 0)
        self.assertEqual(report.events, ["invalid_response"])

    def test_packet_trims_short_metadata_before_large_source_observation(self):
        source = "alpha\nbeta\n" * 72
        data = {"task": "Update the result", "map": "map " * 26, "observation": source}
        limits = {"map": 300, "observation": 1200}
        full = fit_packet(data, limits, 3000, self.root)
        cap = len(full.encode()) - 17
        fitted = fit_packet(data, limits, cap, self.root, shrink_first=("map",))
        self.assertLessEqual(len(fitted.encode()), cap)
        self.assertEqual(json.loads(fitted)["observation"], source)
        self.assertGreater(len(json.loads(fitted)["map"]), 75)

    def test_review_packet_removes_a_whole_file_when_context_is_tight(self):
        data = {"task": "Change the value", "patch": "-value = 1\n+value = 2", "calls_left": 4}
        limits = {"patch": 1600}
        first = "app.py\n" + "value = 2\n" * 24
        second = "other.py\n" + "setting = 3\n" * 30
        single = fit_review_packet(data, limits, 4000, self.root, (first,))
        prompt = fit_review_packet(data, limits, len(single.encode()) + 15, self.root, (first, second))
        self.assertEqual(json.loads(prompt), {**data, "small_files": first})

    def test_gamma_only_benchmark_requires_closure_on_every_case(self):
        row = {"mode": "gamma", "case": "pilot", "repeat": 1, "oracle_pass": True,
               "status": "budget", "workers": [], "frontier": {"tokens": 10, "uncertain": 0}}
        self.assertFalse(compare([row], 1, ("gamma",))["all_gamma_runs_verified"])
        row["status"] = "verified"
        self.assertTrue(compare([row], 1, ("gamma",))["all_gamma_runs_verified"])

    def test_model_cannot_overrule_failure(self):
        result = Harness(Check(), Scripted([{"action": "finish"}]), Workers(), max_calls=1).run(
            self.root, "Set value to two", Verification(("verify",)), mode="frontier",
        )
        self.assertEqual(result.status, "failed")

    def test_gamma_uses_remaining_calls_after_a_finish_with_a_failing_check(self):
        class NoEditWorkers(Workers):
            def run(self, worker, root, task, **options):
                return WorkerReport(worker, 0, {"files": ["app.py"]}, Usage())

        client = Scripted([
            {"action": "finish"},
            {"action": "change", "items": [{"path": "app.py", "old": "value = 1", "new": "value = 2"}]},
            {"action": "finish"},
        ])
        result = Harness(Check(), client, NoEditWorkers(), max_calls=3).run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.events, ["finish", "premature_finish", "change", "finish"])
        self.assertIn("still fails", client.requests[1]["feedback"])
        self.assertEqual(client.phases, ["work", "recovery", "final_review"])

    def test_protect_outside_paths_and_tests(self):
        (self.root / "escape").symlink_to("/etc")
        workspace = Workspace(self.root)
        for path in ("escape/passwd", "../any", ".env"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                workspace.edit(path, None, "new", create=True)
        workspace.edit("tests/check.py", None, "new", create=True)
        with self.assertRaises(ValueError):
            workspace.edit("tests/check.py", "new", "replacement")

    def test_budget_denies_request_and_uncertain_usage_disables_retry(self):
        rates = Rates(Decimal(2), Decimal(10))
        with patch.dict("os.environ", {"OPENAI_API_KEY": "example-for-unit-test"}):
            client = Frontier("openai", "model", rates=rates, usd_cap=Decimal(".001"))
            with patch("mygalia.models.http_json") as send:
                with self.assertRaises(BudgetExhausted):
                    client.call("instructions", "request")
                send.assert_not_called()
            self.assertEqual(client.usage.calls, 0)
            client = Frontier("openai", "model", rates=rates, usd_cap=Decimal(".10"))
            with patch("mygalia.models.http_json", return_value={}) as send:
                with self.assertRaises(ModelError):
                    client.call("instructions", "request")
                with self.assertRaises(BudgetExhausted):
                    client.call("instructions", "request")
                self.assertEqual(send.call_count, 1)
            self.assertEqual(client.usage.uncertain, 1)

    def test_malformed_anthropic_content_keeps_the_reserved_charge(self):
        rates = Rates(Decimal(".10"), Decimal(".50"), Decimal(".01"), Decimal(".20"))
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "example-for-unit-test"}):
            client = Frontier("anthropic", "claude-haiku-5-5", rates=rates, usd_cap=Decimal(".06"))
        with patch("mygalia.models.http_json", return_value={
            "content": None, "usage": {"input_tokens": 400, "output_tokens": 20},
        }) as send:
            with self.assertRaises(ModelError):
                client.call("instructions", "request")
            with self.assertRaises(BudgetExhausted):
                client.call("instructions", "request")
        send.assert_called_once()
        self.assertEqual((client.usage.calls, client.usage.uncertain), (1, 1))
        self.assertGreater(client.usage.usd, Decimal(0))

    def test_truncated_pi_stream_keeps_the_shared_reserved_charge(self):
        class TruncatedStream(BytesIO):
            def read(self, size):
                raise IncompleteRead(b"truncated")

        rates = Rates(Decimal(".10"), Decimal(".50"), Decimal(".01"), Decimal(".20"))
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "example-for-unit-test"}):
            client = Frontier("anthropic", "claude-haiku-5-5", rates=rates, usd_cap=Decimal(".06"))
        bridge = object.__new__(AnthropicPiBridge)
        bridge.frontier = client
        bridge.original_usage = Usage()
        bridge.model, bridge.output, bridge.timeout = client.model, 1200, 5
        data = {"messages": [{"role": "user", "content": "request"}], "stream": True}
        with patch("mygalia.pi.HTTP.open", return_value=TruncatedStream()) as send:
            with self.assertRaises(ModelError):
                bridge.complete(data)
            with self.assertRaises(BudgetExhausted):
                bridge.complete(data)
        send.assert_called_once()
        self.assertEqual((bridge.usage.calls, bridge.usage.uncertain), (1, 1))
        self.assertGreater(bridge.usage.usd, Decimal(0))

    def test_openai_meter_uses_cache_and_includes_reasoning_in_output(self):
        payload = {
            "status": "completed", "output": [
                {"type": "reasoning"},
                {"type": "message", "content": [{"type": "output_text", "text": "answer"}]},
            ],
            "usage": {"input_tokens": 500, "input_tokens_details": {"cached_tokens": 100},
                      "output_tokens": 200, "output_tokens_details": {"reasoning_tokens": 50}},
        }
        rates = Rates(Decimal(2), Decimal(10), Decimal("0.1"))
        with patch.dict("os.environ", {"OPENAI_API_KEY": "example-for-unit-test"}):
            client = Frontier("openai", "model", rates=rates, usd_cap=Decimal(".10"))
            with patch("mygalia.models.http_json", return_value=payload):
                self.assertEqual(client.call("instructions", "request"), "answer")
        self.assertEqual(client.usage.tokens, 700)
        self.assertEqual(client.usage.usd, Decimal(".00281"))

    def test_benchmark_requires_quality_parity_and_both_arms(self):
        def row(mode, passed, tokens):
            return {"case": "sample", "repeat": 1, "mode": mode, "oracle_pass": passed,
                    "status": "verified" if passed else "failed",
                    "frontier": {"calls": 1, "tokens": tokens, "uncertain": 0}, "workers": []}

        baseline = row("frontier", True, 1000)
        gamma = row("gamma", True, 150)
        gamma["workers"] = [{"usage": {"tokens": 1900}}]
        combined = compare([gamma, baseline], 1)
        self.assertTrue(combined["target_met_in_this_sample"])
        self.assertAlmostEqual(combined["paired_weighted_saving"], .85)
        self.assertAlmostEqual(combined["paired_weighted_total_token_saving"], -1.05)
        self.assertAlmostEqual(combined["paired_median_total_token_saving"], -1.05)
        self.assertFalse(combined["total_token_target_met_in_this_sample"])
        gamma["workers"] = [{"usage": {"tokens": 40}}]
        self.assertTrue(compare([gamma, baseline], 1)["total_token_target_met_in_this_sample"])
        self.assertFalse(compare([row("gamma", False, 50), baseline], 1)["target_met_in_this_sample"])

    def test_benchmark_marks_total_tokens_unknown_after_an_unmetered_worker_call(self):
        baseline = {"case": "sample", "repeat": 1, "seconds": 2, "mode": "frontier",
                    "oracle_pass": True, "status": "verified",
                    "frontier": {"calls": 1, "tokens": 1000, "uncertain": 0}, "workers": []}
        gamma = {**baseline, "mode": "gamma", "frontier": {**baseline["frontier"], "tokens": 150},
                 "workers": [{"usage": {"tokens": 50, "uncertain": 1}}]}
        pi = {**baseline, "mode": "pi"}
        report = compare([gamma, baseline, pi], 1, ("gamma", "frontier", "pi"))

        self.assertTrue(report["target_met_in_this_sample"])
        self.assertAlmostEqual(report["paired_weighted_saving"], .85)
        self.assertAlmostEqual(report["gamma_vs_pi"]["supervision_token_saving"], .85)
        self.assertEqual(report["arms"]["gamma"]["local_worker_usage_uncertain"], 1)
        self.assertEqual(report["arms"]["gamma"]["counted_total_tokens"], 200)
        self.assertIsNone(report["arms"]["gamma"]["total_tokens"])
        self.assertIsNone(report["paired_weighted_total_token_saving"])
        self.assertIsNone(report["paired_median_total_token_saving"])
        self.assertFalse(report["total_token_target_met_in_this_sample"])
        self.assertIsNone(report["gamma_vs_pi"]["total_token_saving"])

    def test_benchmark_counts_zero_model_calls_for_an_explicit_settlement_audit_only(self):
        baseline = {"case": "sample", "repeat": 1, "seconds": 2, "mode": "frontier", "oracle_pass": True,
                    "status": "verified", "frontier": {"calls": 1, "tokens": 1000, "uncertain": 0}, "workers": []}
        pi = {**baseline, "mode": "pi"}
        local = {**baseline, "mode": "gamma", "frontier": {"calls": 0, "tokens": 0, "uncertain": 0}}
        modes = ("gamma", "frontier", "pi")
        without_audit = compare([local, baseline, pi], 1, modes)
        self.assertEqual(without_audit["paired_successes"], 0)
        self.assertEqual(without_audit["gamma_vs_pi"]["comparable_pairs"], 0)

        audited = {**local, "settlement_review": "audit", "local_audit_pass": True}
        report = compare([audited, baseline, pi], 1, modes)
        self.assertEqual(report["paired_successes"], 1)
        self.assertEqual(report["paired_weighted_total_token_saving"], 1)
        self.assertTrue(report["total_token_target_met_in_this_sample"])
        self.assertEqual(report["gamma_vs_pi"]["supervision_token_saving"], 1)

        rejected = {**audited, "local_audit_pass": False, "oracle_pass": False, "status": "stopped"}
        report = compare([rejected, baseline, pi], 1, modes)
        self.assertEqual(report["gamma_vs_pi"]["pi_only"], 1)
        self.assertEqual(report["paired_successes"], 0)

    def test_benchmark_distinguishes_a_green_cloud_program_from_a_local_handoff(self):
        row = {"case": "sample", "repeat": 1, "mode": "gamma", "oracle_pass": True,
               "status": "verified", "frontier": {"calls": 2, "tokens": 1600, "uncertain": 0}, "workers": [],
               "frontier_phases": [{"phase": "workbook_program", "check": "PASS"},
                                   {"phase": "review", "check": "PASS", "action": "finish"}]}
        report = compare([row], 1, ("gamma",))
        self.assertEqual(report["local_handoff"], {"first_supervision_after_pass": 0, "accepted_first_review": 0})

    def test_benchmark_checks_unique_case_and_repeat_pairs_against_the_run_plan(self):
        gamma = {"case": "sample", "repeat": 1, "mode": "gamma", "seconds": 2,
                 "oracle_pass": True, "status": "verified",
                 "frontier": {"calls": 1, "tokens": 150, "uncertain": 0}, "workers": []}
        baseline = {**gamma, "mode": "frontier", "frontier": {**gamma["frontier"], "tokens": 1000}}
        pi = {**baseline, "mode": "pi"}

        duplicate = compare([gamma, gamma], 2, ("gamma",))
        self.assertFalse(duplicate["all_gamma_runs_verified"])
        disjoint = compare([gamma, baseline, {**pi, "case": "other"}], 1, ("gamma", "frontier", "pi"))
        self.assertFalse(disjoint["all_planned_runs_recorded"])
        self.assertFalse(disjoint["target_met_in_this_sample"])
        disagreeing_plan = compare([gamma, baseline, pi], 1, ("gamma", "frontier", "pi"),
                                   planned_pairs={("sample", 2)})
        self.assertFalse(disagreeing_plan["target_met_in_this_sample"])

    def test_pi_usage_and_comparison_keep_quality_and_token_counts_separate(self):
        body = (b'data: {"choices":[{"delta":{"content":"part"}}]}\n\n'
                b'data: {"choices":[],"usage":{"prompt_tokens":70,"completion_tokens":9}}\n\n'
                b'data: [DONE]\n\n')
        self.assertEqual(pi_usage(body, stream=True)["prompt_tokens"], 70)
        with self.assertRaises(ModelError):
            pi_usage(b"data: [DONE]\n\n", stream=True)

        def row(mode, passed, tokens, worker_tokens=0):
            return {"case": "sample", "repeat": 1, "mode": mode, "seconds": 2,
                    "oracle_pass": passed, "status": "verified" if passed else "failed",
                    "frontier": {"calls": 1, "tokens": tokens, "uncertain": 0},
                    "workers": [{"usage": {"tokens": worker_tokens}}] if worker_tokens else []}

        gamma = row("gamma", True, 150, 1000)
        baseline = row("frontier", True, 800)
        pi = row("pi", True, 1000)
        report = compare([gamma, baseline, pi], 1, ("gamma", "frontier", "pi"))["gamma_vs_pi"]
        self.assertEqual(report["both"], 1)
        self.assertEqual(report["pi_verification_basis"], "native_end_and_independent_check")
        self.assertAlmostEqual(report["supervision_token_saving"], .85)
        self.assertAlmostEqual(report["total_token_saving"], -.15)
        self.assertFalse(report["higher_verified_success_in_sample"])

    def test_pi_responses_meter_is_shared_and_rejects_remote_tools(self):
        response = {"type": "response.completed",
                    "response": {"usage": {"input_tokens": 400, "output_tokens": 80}}}
        raw = ("data: " + json.dumps(response) + "\n\n").encode()
        rates = Rates(Decimal(2), Decimal(10))
        with patch.dict("os.environ", {"OPENAI_API_KEY": "example-for-unit-test"}):
            client = Frontier("openai", "fixed", rates=rates, usd_cap=Decimal(".06"))
        with patch("mygalia.models.http_json", return_value={
            "status": "completed", "output": [], "usage": {"input_tokens": 200, "output_tokens": 20},
        }):
            client.call("instructions", "request")
        bridge = object.__new__(OpenAIPiBridge)
        bridge.frontier = client
        bridge.original_usage = Usage(calls=1, input=200, output=20, usd=Decimal(".0006"))
        bridge.model, bridge.output, bridge.timeout = "fixed", 1200, 5
        with patch("mygalia.pi.HTTP.open", return_value=BytesIO(raw)) as send:
            with self.assertRaises(ModelError):
                bridge.complete({"input": "request", "tools": [{"type": "web_search"}]})
            with self.assertRaises(ModelError):
                bridge.complete({"input": [{"content": [{"type": "input_image", "image_url": "https://example.test/x"}]}]})
            send.assert_not_called()
            bridge.complete({"input": "request", "stream": True, "model": "unconfigured",
                             "previous_response_id": "unrelated"})
            sent = json.loads(send.call_args.args[0].data)
            self.assertEqual(sent["model"], "fixed")
            self.assertNotIn("previous_response_id", sent)
        self.assertEqual(client.usage.calls, 2)
        self.assertEqual(client.usage.usd, Decimal(".0022"))
        self.assertEqual(bridge.usage.tokens, 480)

    def test_pi_haiku_uses_cumulative_stream_usage_and_same_effort(self):
        events = [
            {"type": "message_start", "message": {"usage": {
                "input_tokens": 400, "output_tokens": 3,
                "cache_read_input_tokens": 120, "cache_creation_input_tokens": 80,
            }}},
            {"type": "message_delta", "usage": {"output_tokens": 18}},
            {"type": "message_delta", "usage": {"input_tokens": None, "output_tokens": 70}},
            {"type": "message_stop"},
        ]
        raw = "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()
        self.assertEqual(anthropic_stream_counts(raw, True), (600, 70, 120, 80))
        with self.assertRaises(ModelError):
            anthropic_stream_counts(b"data: " + json.dumps(events[0]).encode(), True)
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "example-for-unit-test"}):
            client = Frontier("anthropic", "claude-haiku-5-5", rates=Rates(
                Decimal(".10"), Decimal(".50"), Decimal(".01"), Decimal(".20")),
                usd_cap=Decimal(".26"))
        with patch("mygalia.models.http_json", return_value={
            "content": [{"type": "text", "text": "review"}], "usage": {"input_tokens": 100, "output_tokens": 10},
        }) as direct:
            client.call("instructions", "request")
        bridge = object.__new__(AnthropicPiBridge)
        bridge.frontier = client
        bridge.original_usage = Usage(calls=1, input=100, output=10, usd=Decimal(".000015"))
        bridge.model, bridge.output, bridge.timeout = client.model, 1200, 5
        data = {"messages": [{"role": "user", "content": "request"}], "stream": True}
        with patch("mygalia.pi.HTTP.open", return_value=BytesIO(raw)) as send:
            with self.assertRaises(ModelError):
                bridge.complete({**data, "tools": [{"type": "web_search_20250305"}]})
            send.assert_not_called()
            bridge.complete(data)
            relayed = json.loads(send.call_args.args[0].data)
        self.assertEqual(direct.call_args.args[1]["output_config"], relayed["output_config"])
        expected_thinking = {**direct.call_args.args[1]["thinking"],
                             "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
        self.assertEqual(relayed["thinking"], expected_thinking)
        self.assertEqual(send.call_args.args[0].get_header("Anthropic-beta"),
                         "thinking-binding-controls-2026-08-01")
        self.assertEqual(client.usage.calls, 2)
        self.assertEqual(bridge.usage.tokens, 670)

    def test_long_pi_context_stays_inside_shared_haiku_allowance(self):
        rates = Rates(Decimal(".10"), Decimal(".50"), Decimal(".01"), Decimal(".20"))
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "example-for-unit-test"}):
            client = Frontier("anthropic", "claude-haiku-5-5", rates=rates, usd_cap=Decimal(".002"))
        bridge = object.__new__(AnthropicPiBridge)
        bridge.frontier = client
        bridge.original_usage = Usage()
        bridge.model, bridge.output, bridge.timeout = client.model, 1200, 5
        data = {"messages": [{"role": "user", "content": "x" * 30_000}]}
        with patch("mygalia.pi.HTTP.open") as send:
            with self.assertRaises(BudgetExhausted):
                bridge.complete(data)
            send.assert_not_called()
        client.usd_cap = Decimal(".26")
        raw = json.dumps({"usage": {"input_tokens": 8200, "output_tokens": 100}}).encode()
        with patch("mygalia.pi.HTTP.open", return_value=BytesIO(raw)):
            bridge.complete(data)
        self.assertEqual(bridge.usage.tokens, 8300)
        self.assertEqual(client.usage.usd, Decimal(".00087"))

    def test_light_haiku_review_changes_only_thinking_configuration(self):
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "example-for-unit-test"}):
            client = Frontier("anthropic", "claude-haiku-5-5", usd_cap=Decimal(".26"))
        with patch("mygalia.models.http_json", return_value={
            "content": [{"type": "text", "text": '{"action":"finish"}'}],
            "usage": {"input_tokens": 130, "output_tokens": 10},
        }) as send:
            client.call("instructions", "request", light_review=True)
            client.call("instructions", "request")
        light, full = [call.args[1] for call in send.call_args_list]
        self.assertEqual(light.pop("thinking"), {"type": "disabled"})
        self.assertEqual(full.pop("thinking"), {"type": "adaptive"})
        self.assertEqual(light, full)

    def test_gamma_haiku_review_uses_structured_reply_and_reserves_short_light_output(self):
        rates = Rates(Decimal(".10"), Decimal(".50"), Decimal(".01"), Decimal(".20"))
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "example-for-unit-test"}):
            client = Frontier("anthropic", "claude-haiku-5-5", rates=rates, usd_cap=Decimal(".00050"))
        response = {
            "content": [{"type": "text", "text": '{"action":"finish"}'}],
            "usage": {"input_tokens": 400, "output_tokens": 10},
        }
        with patch("mygalia.models.http_json", return_value=response) as send:
            self.assertEqual(client.call("instructions", "request", light_review=True, phase="review"),
                             '{"action":"finish"}')
            with self.assertRaises(BudgetExhausted):
                client.call("instructions", "request", phase="review")
        send.assert_called_once()
        payload = send.call_args.args[1]
        self.assertEqual(payload["max_tokens"], 256)
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(payload["output_config"]["effort"], "low")
        self.assertEqual(payload["output_config"]["format"]["type"], "json_schema")
        actions = payload["output_config"]["format"]["schema"]["properties"]["action"]["enum"]
        self.assertEqual(actions, ["finish", "inspect", "repair", "stop"])
        self.assertEqual(client.usage.tokens, 410)

    def test_haiku_complete_draft_review_uses_its_own_output_cap_without_thinking(self):
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "example-for-unit-test"}):
            client = Frontier("anthropic", "claude-haiku-5-5", usd_cap=Decimal(".06"))
        with patch("mygalia.models.http_json", return_value={
            "content": [{"type": "text", "text": '{"action":"finish"}'}],
            "usage": {"input_tokens": 400, "output_tokens": 10},
        }) as send:
            client.call("instructions", "request", light_review=True, phase="draft_review", output_tokens=768)
        payload = send.call_args.args[1]
        self.assertEqual(payload["max_tokens"], 768)
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(payload["output_config"]["format"]["type"], "json_schema")

    def test_haiku_work_accepts_structured_exact_edit_with_adaptive_thinking(self):
        reply = '{"action":"change","items":[{"path":"app.py","old":"value = 1","new":"value = 2"}]}'
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "example-for-unit-test"}):
            client = Frontier("anthropic", "claude-haiku-5-5", usd_cap=Decimal(".06"))
        with patch("mygalia.models.http_json", return_value={
            "content": [{"type": "text", "text": reply}],
            "usage": {"input_tokens": 400, "output_tokens": 33},
        }) as send:
            self.assertEqual(client.call("instructions", "request", phase="work"), reply)
        payload = send.call_args.args[1]
        self.assertEqual(payload["max_tokens"], 1200)
        self.assertEqual(payload["thinking"], {"type": "adaptive"})
        properties = payload["output_config"]["format"]["schema"]["properties"]
        self.assertIn("change", properties["action"]["enum"])
        self.assertEqual(properties["items"]["items"]["properties"]["old"], {"type": "string"})

    def test_local_final_review_schema_excludes_inspection(self):
        client = Frontier("ollama", "local")
        with patch("mygalia.models.http_json", return_value={
            "message": {"content": '{"action":"finish"}'}, "prompt_eval_count": 123, "eval_count": 8,
        }) as send:
            self.assertEqual(client.call("instructions", "request", phase="final_review"), '{"action":"finish"}')
        schema = send.call_args.args[1]["format"]
        self.assertEqual(schema["properties"]["action"]["enum"], ["finish", "repair", "stop"])

    def test_reconsideration_schema_allows_deletion_confirmation_for_haiku_and_ollama(self):
        reply = '{"action":"retract","path":"obsolete.py","confirm_deleted":true,"summary":"Requested deletion."}'
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "example-for-unit-test"}):
            haiku = Frontier("anthropic", "claude-haiku-5-5", usd_cap=Decimal(".06"))
        with patch("mygalia.models.http_json", side_effect=[
            {"content": [{"type": "text", "text": reply}], "usage": {"input_tokens": 130, "output_tokens": 20}},
            {"message": {"content": reply}, "prompt_eval_count": 130, "eval_count": 20},
        ]) as send:
            for client in (haiku, Frontier("ollama", "local")):
                self.assertEqual(client.call("instructions", "request", phase="reconsider"), reply)
        remote, local = [call.args[1] for call in send.call_args_list]
        for schema in (remote["output_config"]["format"]["schema"], local["format"]):
            self.assertEqual(schema["properties"]["confirm_deleted"], {"type": "boolean"})
            self.assertNotIn("confirm_deleted", schema["required"])


if __name__ == "__main__":
    unittest.main()
