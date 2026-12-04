import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from mygalia.harness import (
    PUBLIC_PROBE_RESUME_SYSTEM, Harness, Verification, code_dependency_paths, extend_public_probe_packet,
    fit_code_package_review, fit_wide_review, fit_work_handoff, focused_rule_excerpt, public_probe_packet,
    retain_work_contracts,
)
from mygalia.models import FOCUSED_EDIT_SCHEMA, FOCUSED_FOLLOWUP_SCHEMA, Usage
from mygalia.public_probe import PublicProbe as PublicDiagnosticProbe, PublicProbeResult
from mygalia.sandbox import CommandResult
from mygalia.workers import WorkerReport
from mygalia.workspace import Workspace


_EMAIL = "operations@example.test"
_TASK = "Use policy.md to finish the routing correction."
_DIAGNOSTIC = "The public routing check still needs the output flag set."
_MAP = ("policy.md", "dispatch/plan.py", "dispatch/cli.py")


class WorkerFixture:
    def run(self, worker, root, instruction, **options):
        if worker == "spider":
            return WorkerReport(worker, 0, {"files": list(_MAP), "links": []}, Usage())
        plan = root / "dispatch/plan.py"
        plan.write_text(plan.read_text().replace("mode = 1", "mode = 2"))
        return WorkerReport(worker, 0, {}, Usage(), "Stopped after the local edit")


class CheckFixture:
    def run(self, root, *args, **kwargs):
        if (root / "dispatch/writer.py").read_text().endswith("ready = True\n"):
            return CommandResult(0, "passed")
        return CommandResult(1, _DIAGNOSTIC)


class FrontierFixture:
    def __init__(self, actions, *, input_bytes=8000):
        self.usage = Usage()
        self.actions = iter(actions)
        self.input_bytes = input_bytes
        self.requests = []
        self.light_replies = []

    def call(self, system, prompt, *, phase, **options):
        self.requests.append((phase, system, prompt))
        self.light_replies.append(options.get("light_review", False))
        self.usage.calls += 1
        return json.dumps(next(self.actions))


class VoraceDependencyHandoffTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        source = self.root / "dispatch"
        source.mkdir()
        (source / "__init__.py").write_text("")
        (source / "plan.py").write_text("from .windows import merge\nfrom .revisions import newest\n"
                                       "from .test_control import guard\nimport outside\nmode = 1\n")
        (source / "cli.py").write_text("from .writer import ready\n")
        (source / "windows.py").write_text("def merge(items):\n    return sorted(items)\n")
        (source / "revisions.py").write_text("def newest(items):\n    return max(items)\n")
        (source / "writer.py").write_text("from .encoding import default\nready = False\n")
        (source / "encoding.py").write_text("default = 'utf-8'\n")
        (source / "test_control.py").write_text("guard = 'protected test detail'\n")
        (self.root / "outside.py").write_text("label = 'unproven absolute import'\n")
        (self.root / "policy.md").write_text(f"Questions go to {_EMAIL}.\n")
        self.workspace = Workspace(self.root)

    def test_partial_local_fix_transfers_complete_dependencies_only_on_first_work(self):
        frontier = FrontierFixture([
            {"action": "inspect", "items": [{"kind": "read", "path": "dispatch/writer.py"}]},
            {"action": "change", "items": [{"path": "dispatch/writer.py", "old": "ready = False", "new": "ready = True"}]},
            {"action": "finish"},
        ])
        report = Harness(CheckFixture(), frontier, WorkerFixture(), max_calls=4, vorace=True, profile="code",
                         cocoon="full").run(self.root, _TASK, Verification(("verify",)))

        self.assertEqual(report.status, "verified")
        self.assertEqual([phase for phase, *_ in frontier.requests], ["work", "work", "review"])
        _, system, first = frontier.requests[0]
        packet = json.loads(first)
        self.assertLessEqual(len((system + first).encode()), frontier.input_bytes)
        self.assertEqual(packet["task"], _TASK)
        self.assertEqual(packet["verification"], _DIAGNOSTIC)
        self.assertIn("+mode = 2", packet["patch"])
        self.assertNotIn(_EMAIL, first)
        self.assertIn("Questions go to __COCOON_", packet["small_files"])
        self.assertIn("dispatch/plan.py\nfrom .windows import merge", packet["small_files"])
        self.assertIn("dispatch/writer.py\nfrom .encoding import default", packet["small_files"])
        self.assertIn("dispatch/encoding.py\ndefault = 'utf-8'", packet["small_files"])
        self.assertNotIn("protected test detail", first)
        self.assertNotIn("unproven absolute import", first)
        self.assertEqual(report.frontier_phases[0]["code_dependency_handoff"], 7)
        self.assertNotIn("code_dependency_handoff", report.frontier_phases[1])
        self.assertIn("2: ready = False", json.loads(frontier.requests[1][2])["observation"])

    def test_failed_pi_repair_transfers_current_edit_evidence_to_the_first_gamma_turn(self):
        frontier = FrontierFixture([
            {"action": "change", "items": [
                {"path": "dispatch/writer.py", "start": 2, "end": 2, "new": "ready = True"},
            ]},
            {"action": "finish"},
        ])
        frontier.provider = "anthropic"

        class PiRepair:
            version = "fixture"

            def repair(self, root, *_args, **_kwargs):
                frontier.usage.calls += 1
                source = root / "dispatch" / "writer.py"
                source.write_text(source.read_text().replace("ready = False", "ready = False  # keep current scope"))
                return SimpleNamespace(status="budget", native_termination={}, read_selectors=(
                    ("dispatch/writer.py", 2), ("dispatch/test_control.py", 1),
                ))

        pi = PiRepair()
        pi.frontier = frontier
        report = Harness(CheckFixture(), frontier, WorkerFixture(), max_calls=3, vorace=True, profile="code",
                         worker_policy="none", pi_repair=pi).run(
            self.root, _TASK, Verification(("verify",)),
        )
        self.assertEqual(report.status, "verified")
        self.assertEqual(len(frontier.requests), 2)
        self.assertEqual(report.frontier_phases[0]["check_after"], 1)
        self.assertEqual(report.frontier_phases[0]["read_handoff_windows"], 1)
        _, system, first = frontier.requests[0]
        self.assertLessEqual(len((system + first).encode()), frontier.input_bytes)
        self.assertIn("2: ready = False  # keep current scope", json.loads(first)["observation"])
        self.assertNotIn("protected test detail", first)
        self.assertIn("change", report.events)
        self.assertEqual(frontier.requests[-1][0], "final_review")

    def run_with_public_probe(self, edit=None, *, source="dispatch/writer.py",
                              edit_path="dispatch/writer.py", stale_source=False, max_calls=4, runtime_failure=False,
                              concurrent_edit=False, verification_failure=None, review_reserve=2):
        requests, pi_calls, checks = [], [], []
        actions = [{"action": "finish"}]
        if edit is not None:
            actions.insert(0, {"action": "change", "items": [
                {"path": edit_path, "start": 2, "end": 2, "new": edit},
            ]})
        frontier = FrontierFixture(actions)
        frontier.provider, frontier.model = "anthropic", "claude-haiku-5-5"

        class PublicProbe:
            def run(self, _sandbox, root, *, assertion):
                assert assertion == ("Expected capacity" if runtime_failure else "")
                requests.append(root)
                if stale_source:
                    path = root / "dispatch/writer.py"
                    path.write_text(path.read_text().replace("ready = False", "ready = False  # changed externally"))
                return SimpleNamespace(control="accepted", variant="capacity",
                                       diagnostic=None,
                                       items=({"kind": "read", "path": source, "start": 2},))

        class ObservedCheck(CheckFixture):
            def run(self, root, *args, **kwargs):
                result = super().run(root, *args, **kwargs)
                if runtime_failure and result.code == 1:
                    path = root / "dispatch/writer.py"
                    current = path.read_text()
                    if "ready = None" in current:
                        if concurrent_edit and "external = True" not in current:
                            path.write_text(current + "external = True\n")
                        if verification_failure == "transport":
                            raise OSError("Synthetic verifier access failure")
                        if verification_failure == "timeout":
                            result = CommandResult(124, "Command timed out", timed_out=True)
                        else:
                            result = CommandResult(1, "Traceback (most recent call last):\nTypeError: Broken return")
                    else:
                        result = CommandResult(1, "AssertionError: Expected capacity")
                checks.append(result.code)
                return result

        class PiRepair:
            version = "fixture"

            def repair(self, root, _task, _verifier, initial, *, calls, **_kwargs):
                path = root / "dispatch/writer.py"
                current = path.read_text()
                pi_calls.append((calls, initial.code, current, len(frontier.requests)))
                frontier.usage.calls += 1
                path.write_text(re.sub(r"(?m)^ready = False.*$", "ready = True", current))
                return SimpleNamespace(status="handoff", native_termination={}, read_selectors=())

        pi = PiRepair()
        pi.frontier = frontier
        report = Harness(ObservedCheck(), frontier, WorkerFixture(), max_calls=max_calls, vorace=True,
                         profile="code", worker_policy="none", pi_repair=pi, public_probe=PublicProbe(),
                         pi_review_reserve=review_reserve).run(
                             self.root, _TASK, Verification(("verify",)))
        self.assertEqual(requests, [self.root] if max_calls >= review_reserve + 2 else [])
        self.assertEqual(checks[0], 1)
        self.assertEqual(checks[-1], 1 if concurrent_edit else 0)
        self.assertEqual(report.status, "stopped" if concurrent_edit else "verified")
        self.assertEqual(report.verification["code"], checks[-1])
        return frontier, pi_calls, report

    def test_public_probe_preserves_pi_fallback_on_the_lowest_call_budget(self):
        frontier, pi_calls, report = self.run_with_public_probe(max_calls=3)
        self.assertEqual([phase for phase, *_ in frontier.requests], ["review"])
        self.assertEqual([(calls, code) for calls, code, *_ in pi_calls], [(1, 1)])
        self.assertEqual(report.frontier["calls"], 2)

    def test_three_review_calls_preserve_one_pi_repair_at_the_lowest_budget(self):
        frontier, pi_calls, report = self.run_with_public_probe(max_calls=4, review_reserve=3)
        self.assertEqual([phase for phase, *_ in frontier.requests], ["review"])
        self.assertEqual([(calls, code) for calls, code, *_ in pi_calls], [(1, 1)])
        self.assertEqual(report.frontier["calls"], 2)

    def test_probe_uses_the_declared_assertion_label_without_sending_verifier_text(self):
        class CheckAndProbe(CheckFixture):
            def run(self, root, argv, **kwargs):
                if argv[0] == "public-probe":
                    calls.append(argv)
                    return CommandResult(0, json.dumps({
                        "control": "accepted", "variant": "duplicate",
                        "reads": [{"path": "dispatch/writer.py", "start": 2}],
                    }))
                result = super().run(root, argv, **kwargs)
                return (CommandResult(1, '  File "/oracle/private.py", line 4, in capacity\n'
                                         'AssertionError: Expected event_collision for private-test-row-329')
                        if result.code else result)

        for edit_before_pi in (True, False):
            with self.subTest(edit_before_pi=edit_before_pi):
                (self.root / "dispatch/writer.py").write_text("from .encoding import default\nready = False\n")
                calls = []
                frontier = FrontierFixture([
                    {"action": "change", "items": [
                        {"path": "dispatch/writer.py", "start": 2, "end": 2, "new": "ready = True"},
                    ]},
                    {"action": "finish"},
                ])
                probe = PublicDiagnosticProbe(("public-probe",), ("capacity", "event_collision"),
                                              edit_before_pi=edit_before_pi)
                report = Harness(CheckAndProbe(), frontier, WorkerFixture(), max_calls=2, vorace=True, profile="code",
                                 worker_policy="none", public_probe=probe).run(
                                     self.root, _TASK, Verification(("verify",)))
                self.assertEqual(calls, [["public-probe", "event_collision"]])
                self.assertEqual(report.status, "verified")
                self.assertEqual([phase for phase, *_ in frontier.requests], ["public_probe", "final_review"])
                self.assertEqual(report.frontier_phases[0]["diagnostic"], "event_collision")
                packet = frontier.requests[0][2]
                self.assertIn("event_collision", packet)
                self.assertNotIn("/oracle/private.py", packet)
                self.assertNotIn("private-test-row", packet)

    def test_pi_startup_replaces_the_map_with_current_named_probe_locations(self):
        path = "dispatch/writer.py"
        policy = "Apply the public routing policy.\n"
        (self.root / "policy.md").write_text(policy)
        cases = (("capacity", 3, True, [2]), ("capacity", 4, True, [2, 4]),
                 ("capacity", 4, False, [2]), ("other", 3, True, []))
        for label, budget, edit_before_pi, expected_starts in cases:
            with self.subTest(label=label, budget=budget, edit_before_pi=edit_before_pi):
                probe_edits = budget == 4 and edit_before_pi
                writer = self.root / path
                writer.write_text("from .encoding import default\nready = False\n")
                probe_calls, pi_tasks = [], []

                class CheckAndProbe(CheckFixture):
                    def run(self, root, argv, **kwargs):
                        if argv[0] == "public-probe":
                            first = (root / path).read_text().splitlines().index("ready = False") + 1
                            probe_calls.append((argv, first))
                            return CommandResult(0, json.dumps({
                                "control": "accepted", "variant": "rejected",
                                "reads": [{"path": path, "start": first}],
                            }))
                        checked = super().run(root, argv, **kwargs)
                        if checked.code:
                            return CommandResult(1, f"AssertionError: Expected {label} from the independent check")
                        return checked

                class PiRepair:
                    version = "fixture"

                    def repair(self, root, task, _verifier, initial, *, calls, **_kwargs):
                        pi_tasks.append((task, initial, calls))
                        self.frontier.usage.calls += 1
                        current = root / path
                        current.write_text(current.read_text().replace("ready = False", "ready = True"))
                        return SimpleNamespace(status="handoff", native_termination={}, read_selectors=())

                actions = [{"action": "finish"}]
                if probe_edits:
                    actions.insert(0, {"action": "change", "items": [
                        {"path": path, "start": 2, "end": 2, "new": "mode = 1\nlimit = 2\nready = False"},
                    ]})
                frontier = FrontierFixture(actions)
                frontier.provider = "anthropic"
                pi = PiRepair()
                pi.frontier = frontier
                probe = PublicDiagnosticProbe(("public-probe",), diagnostics=("capacity",),
                                              edit_before_pi=edit_before_pi)
                report = Harness(CheckAndProbe(), frontier, WorkerFixture(), max_calls=budget, vorace=True,
                                 profile="code", worker_policy="none", pi_repair=pi, public_probe=probe).run(
                                     self.root, _TASK, Verification(("verify",)))

                self.assertEqual(probe_calls, [(["public-probe", "capacity"], start) for start in expected_starts])
                self.assertEqual(report.status, "verified")
                self.assertEqual(report.verification["code"], 0)
                self.assertIs(report.settings["public_probe_edit_before_pi"], edit_before_pi)
                self.assertEqual([phase for phase, *_ in frontier.requests],
                                 ["public_probe", "review"] if probe_edits else ["review"])
                (task, initial, pi_calls), = pi_tasks
                self.assertTrue(task.startswith(_TASK + "\n"))
                self.assertEqual(initial.output, f"AssertionError: Expected {label} from the independent check")
                self.assertEqual(pi_calls, budget - int(probe_edits) - 2)
                packet = json.loads(task.splitlines()[-1])
                self.assertEqual(packet["cited_documents"], {"policy.md": policy})
                phase = next(turn for turn in report.frontier_phases if turn["phase"] == "pi_repair")
                if expected_starts:
                    self.assertNotIn("python_map", packet)
                    self.assertEqual(packet["public_reproduction"], {
                        "diagnostic": "capacity", "control": "accepted", "variant": "rejected",
                        "locations": [{"path": path, "start": expected_starts[-1]}],
                        "source_windows": [{"location": 1, "text": f"{expected_starts[-1]}: ready = False"}],
                    })
                    self.assertEqual(phase["public_probe_windows"], 1)
                    self.assertEqual(phase["public_probe_source_windows"], 1)
                else:
                    self.assertIn("python_map", packet)
                    self.assertNotIn("public_reproduction", packet)
                    self.assertNotIn("public_probe_windows", phase)
                    self.assertNotIn("ready = False", task)

    def test_named_probe_resumes_from_pi_only_with_all_current_windows(self):
        path, helper = "dispatch/writer.py", "dispatch/revisions.py"
        (self.root / "policy.md").write_text("Apply the public routing policy.\n")
        for scenario in ("current", "same_diagnostic", "unmatched", "stale", "already_attempted", "pi_first"):
            with self.subTest(scenario=scenario):
                pi_first = scenario == "pi_first"
                completes = scenario in {"current", "same_diagnostic", "pi_first"}
                already_attempted = scenario == "already_attempted"
                writer = self.root / path
                writer.write_text("from .encoding import default\nready = False\n")
                (self.root / helper).write_text("def newest(items):\n    return max(items)\n")
                before = self.workspace.snapshot()
                probe_calls, schemas = [], []

                class CheckAndProbe(CheckFixture):
                    def run(self, root, argv, **kwargs):
                        if argv[0] == "public-probe":
                            probe_calls.append(argv[1:])
                            selectors = [{"path": path, "start": 2}]
                            if "prepared by Pi" in (root / path).read_text():
                                selectors = [{"path": path, "start": 4}, {"path": helper, "start": 2}]
                            return CommandResult(0, json.dumps({
                                "control": "accepted", "variant": "rejected", "reads": selectors,
                            }))
                        checked = super().run(root, argv, **kwargs)
                        if checked.code:
                            diagnostic = "capacity"
                            if scenario != "same_diagnostic" and "prepared by Pi" in (root / path).read_text():
                                diagnostic = "unknown" if scenario == "unmatched" else "revision_conflict"
                            return CommandResult(1, f"AssertionError: Expected {diagnostic}")
                        return checked

                class PiRepair:
                    version = "fixture"

                    def repair(self, root, _task, _verifier, initial, *, calls, **_kwargs):
                        assert calls == (2 if pi_first else 1) and initial.code == 1
                        self.frontier.usage.calls += calls
                        if not already_attempted:
                            (root / path).write_text("from .encoding import default\n"
                                                     "limit = 2\nmode = 1\nready = False  # prepared by Pi\n")
                        if scenario == "stale":
                            (root / helper).write_text("revision = 2\n")
                        return SimpleNamespace(status="budget", native_termination={}, read_selectors=())

                class CapturingFrontier(FrontierFixture):
                    def call(self, system, prompt, *, phase, **options):
                        schemas.append(options.get("format_schema"))
                        return super().call(system, prompt, phase=phase, **options)

                actions = [{"action": "stop", "summary": "The first repair did not pass."}]
                if completes:
                    actions = [{"action": "change", "items": [
                        {"path": path, "start": 4, "end": 4, "new": "ready = True"},
                    ]}, {"action": "finish"}]
                if already_attempted:
                    actions.insert(0, {"action": "stop", "summary": "The observed source does not identify a fix."})
                frontier = CapturingFrontier(actions)
                frontier.provider = "anthropic"
                pi = PiRepair()
                pi.frontier = frontier
                probe = PublicDiagnosticProbe(("public-probe",), diagnostics=("capacity", "revision_conflict"),
                                              edit_before_pi=not pi_first)
                budget = 4 if already_attempted or pi_first else 3
                report = Harness(CheckAndProbe(), frontier, WorkerFixture(), max_calls=budget, vorace=True,
                                 profile="code", worker_policy="none", pi_repair=pi, public_probe=probe).run(
                                     self.root, _TASK, Verification(("verify",)))

                expected_probes = [["capacity"]]
                if scenario not in {"unmatched", "already_attempted"}:
                    expected_probes.append(["capacity" if scenario == "same_diagnostic" else "revision_conflict"])
                self.assertEqual(probe_calls, expected_probes)
                pi_phase = next(turn for turn in report.frontier_phases if turn["phase"] == "pi_repair")
                self.assertEqual(pi_phase["check_after"], 1)
                if not completes:
                    self.assertEqual(report.status, "stopped")
                    self.assertEqual(report.verification["code"], 1)
                    self.assertNotIn("public_resume_windows", pi_phase)
                    self.assertNotIn("public_probe_resume", [phase for phase, *_ in frontier.requests])
                    if already_attempted:
                        self.assertEqual(self.workspace.snapshot(), before)
                        self.assertEqual(report.verification["output"], "AssertionError: Expected capacity")
                        self.assertEqual([phase for phase, *_ in frontier.requests], ["public_probe", "direct_work"])
                        self.assertEqual([turn["action"] for turn in report.frontier_phases], ["stop", "budget", "stop"])
                        self.assertEqual(json.loads(frontier.requests[-1][2])["calls_left"], 2)
                        self.assertEqual(report.frontier["calls"], 3)
                    continue

                self.assertEqual(pi_phase["public_probe_windows"], 1)
                self.assertEqual(pi_phase["public_resume_windows"], 2)
                self.assertEqual(report.status, "verified")
                self.assertEqual(report.verification["code"], 0)
                self.assertEqual([phase for phase, *_ in frontier.requests], ["public_probe_resume", "final_review"])
                self.assertEqual([turn["action"] for turn in report.frontier_phases], ["budget", "change", "finish"])
                self.assertEqual(schemas[0], FOCUSED_EDIT_SCHEMA)
                packet = json.loads(frontier.requests[0][2])
                self.assertIn("4: ready = False  # prepared by Pi", packet["observation"])
                self.assertIn("2:     return max(items)", packet["observation"])
                self.assertNotIn("2: ready = False", packet["observation"])
                self.assertEqual(report.frontier["calls"], budget)

    def test_named_probe_tracks_one_new_failure_before_pi_without_spending_the_reserve(self):
        path, helper = "dispatch/writer.py", "dispatch/revisions.py"
        old_source = "from .encoding import default\nready = False\n"
        changed_source = "from .encoding import default\ncapacity_ok = True\nready = False\n"
        private_detail = "Private verifier body must stay out of public-probe requests."
        for scenario, budget in (("new_label", 5), ("same_label", 5), ("weak_budget", 4), ("partial_edit", 5)):
            with self.subTest(scenario=scenario):
                (self.root / path).write_text(old_source)
                probes, pi_calls = [], []

                class CheckAndProbe(CheckFixture):
                    def run(self, root, argv, **kwargs):
                        current = (root / path).read_text()
                        edited = current == changed_source
                        if argv[0] == "public-probe":
                            probes.append((argv[1], edited))
                            return CommandResult(0, json.dumps({
                                "control": "accepted", "variant": "rejected",
                                "reads": [{"path": path, "start": 3 if edited else 2}, {"path": helper, "start": 2}],
                            }))
                        result = super().run(root, argv, **kwargs)
                        if result.code:
                            label = "revision_conflict" if edited and scenario != "same_label" else "capacity"
                            return CommandResult(1, private_detail + f"\nAssertionError: Expected {label}")
                        return result

                class PiRepair:
                    version = "fixture"

                    def repair(self, root, _task, _verification, initial, *, calls, **_kwargs):
                        writer = root / path
                        pi_calls.append((calls, initial.code, writer.read_text()))
                        self.frontier.usage.calls += 1
                        writer.write_text(writer.read_text().replace("ready = False", "ready = True"))
                        return SimpleNamespace(status="handoff", native_termination={}, read_selectors=())

                first_items = [{"path": path, "start": 2, "end": 2, "new": "capacity_ok = True\nready = False"}]
                if scenario == "partial_edit":
                    first_items.append({"path": helper, "start": 4, "end": 4, "new": "return 0"})
                actions = [{"action": "change", "items": first_items}]
                if scenario == "new_label":
                    actions.append({"action": "change", "items": [
                        {"path": path, "start": 3, "end": 3, "new": "ready = True"},
                    ]})
                frontier = FrontierFixture([*actions, {"action": "finish"}])
                frontier.provider = "anthropic"
                pi = PiRepair()
                pi.frontier = frontier
                probe = PublicDiagnosticProbe(("public-probe",), diagnostics=("capacity", "revision_conflict"),
                                              followup=True)
                report = Harness(CheckAndProbe(), frontier, WorkerFixture(), max_calls=budget, vorace=True,
                                 profile="code", worker_policy="none", pi_repair=pi, public_probe=probe).run(
                                     self.root, _TASK, Verification(("verify",)))

                next_label = "capacity" if scenario == "same_label" else "revision_conflict"
                self.assertEqual(probes, [("capacity", False), (next_label, True)])
                self.assertEqual(report.status, "verified")
                self.assertEqual(report.verification["code"], 0)
                self.assertEqual(report.changes, [path])
                first = report.frontier_phases[0]
                self.assertEqual(first["check_after"], 1)
                self.assertEqual(first["change_batch"], {"requested": len(first_items), "applied": 1,
                                                         "rejected": len(first_items) - 1})
                self.assertNotIn(private_detail, json.dumps(frontier.requests))
                if scenario == "new_label":
                    self.assertEqual(pi_calls, [])
                    self.assertEqual([phase for phase, *_ in frontier.requests],
                                     ["public_probe", "public_probe_followup", "review"])
                    self.assertEqual(report.frontier_phases[1]["check_after"], 0)
                    packet = json.loads(frontier.requests[1][2])
                    self.assertIn("3: ready = False", packet["observation"])
                    self.assertNotIn("2: ready = False", packet["observation"])
                else:
                    self.assertEqual([phase for phase, *_ in frontier.requests], ["public_probe", "review"])
                    self.assertEqual(pi_calls, [(budget - 3, 1, changed_source)])
                self.assertEqual(report.frontier["calls"], 3)

    def test_new_public_probe_failure_can_read_once_and_edit_only_visible_current_lines(self):
        path, helper = "dispatch/writer.py", "dispatch/revisions.py"
        initial_source = "from .encoding import default\nready = False\n"
        helper_source = f"# Contact {_EMAIL}\ndef newest(items):\n    return max(items)\n"
        private_detail = "Private verifier body never belongs in the probe packet."
        for scenario in ("current", "two_windows", "duplicate", "protected", "stale", "out_of_window", "second_inspect", "reserve"):
            with self.subTest(scenario=scenario):
                (self.root / path).write_text(initial_source)
                (self.root / helper).write_text(helper_source)
                other = "dispatch/windows.py"
                (self.root / other).write_text(f"def merge(items):\n    return sorted(items)\n# Contact {_EMAIL}\n")
                first = {"kind": "read", "path": helper, "start": 3}
                items = {
                    "two_windows": [first, {"kind": "read", "path": other, "start": 2}],
                    "duplicate": [{"kind": "read", "path": path, "start": 3}],
                    "protected": [{"kind": "read", "path": "dispatch/test_control.py", "start": 1}],
                }.get(scenario, [first])
                probes, schemas = [], []

                class CheckAndProbe:
                    def run(self, root, argv, **kwargs):
                        writer = (root / path).read_text()
                        revised = "capacity_ok = True" in writer
                        if argv[0] == "public-probe":
                            probes.append(argv[1])
                            return CommandResult(0, json.dumps({"control": "accepted", "variant": "rejected",
                                                               "reads": [{"path": path, "start": 3 if revised else 2}]}))
                        if revised and "return min(items)" in (root / helper).read_text():
                            return CommandResult(0, "passed")
                        label = "revision_conflict" if revised else "capacity"
                        return CommandResult(1, private_detail + f"\nAssertionError: Expected {label}")

                class Inspector(FrontierFixture):
                    def call(self, system, prompt, *, phase, **options):
                        self.usage.calls += 1
                        self.requests.append((phase, system, prompt))
                        schemas.append(options.get("format_schema"))
                        if phase == "public_probe":
                            return json.dumps({"action": "change", "items": [
                                {"path": path, "start": 2, "end": 2, "new": "capacity_ok = True\nready = False"},
                            ]})
                        if phase == "public_probe_followup":
                            if scenario == "reserve":
                                return '{"action":"stop"}'
                            if scenario == "stale":
                                (self.root / helper).write_text(helper_source + "marker = 1\n")
                            return json.dumps({"action": "inspect", "items": items})
                        if phase == "public_probe_followup_edit":
                            if scenario == "second_inspect":
                                return json.dumps({"action": "inspect", "items": items})
                            start = 2 if scenario == "out_of_window" else 3
                            return json.dumps({"action": "change", "items": [
                                {"path": helper, "start": start, "end": start, "new": "    return min(items)"},
                            ]})
                        return '{"action":"finish"}' if phase in {"review", "final_review"} else '{"action":"stop"}'

                frontier = Inspector([])
                frontier.root = self.root
                frontier.provider = "anthropic"
                budget = 3 if scenario == "reserve" else 4
                probe = PublicDiagnosticProbe(("public-probe",), diagnostics=("capacity", "revision_conflict"), followup=True)
                report = Harness(CheckAndProbe(), frontier, WorkerFixture(), max_calls=budget, vorace=True,
                                 profile="code", worker_policy="none", public_probe=probe, cocoon="full").run(
                                     self.root, _TASK, Verification(("verify",)))
                self.assertEqual(probes, ["capacity", "revision_conflict"])
                probe_requests = [request for request in frontier.requests if request[0].startswith("public_probe")]
                self.assertNotIn(private_detail, json.dumps(probe_requests))
                self.assertNotIn(_EMAIL, json.dumps(frontier.requests))
                self.assertEqual(schemas[0], FOCUSED_EDIT_SCHEMA)
                self.assertEqual(schemas[1], FOCUSED_EDIT_SCHEMA if scenario == "reserve" else FOCUSED_FOLLOWUP_SCHEMA)
                phases = [phase for phase, *_ in frontier.requests]
                followup = report.frontier_phases[1]
                if scenario in {"duplicate", "protected", "stale", "reserve"}:
                    self.assertNotIn("public_probe_followup_edit", phases)
                    if scenario == "reserve":
                        self.assertNotIn("inspection_batch", followup)
                    else:
                        batch = followup["inspection_batch"]
                        self.assertTrue(batch["rejected"])
                        self.assertEqual(batch["processed"], 0)
                        self.assertEqual(batch.get("reason"), "stale_revision" if scenario == "stale" else None)
                else:
                    self.assertEqual(phases.count("public_probe_followup_edit"), 1)
                    self.assertEqual(schemas[2], FOCUSED_EDIT_SCHEMA)
                    self.assertEqual(followup["inspection_batch"], {"requested": len(items), "processed": len(items),
                                                                    "deferred": 0, "rejected": False})
                    old, new = (json.loads(request[2]) for request in frontier.requests[1:3])
                    self.assertEqual(new["contract_excerpt"], old["contract_excerpt"])
                    self.assertIn("__COCOON_", new["contract_excerpt"])
                    self.assertEqual(new["task"], old["task"])
                    self.assertEqual(new["verification"], old["verification"])
                    self.assertTrue(new["observation"].startswith(old["observation"] + "\n"))
                    self.assertIn("3:     return max(items)", new["observation"])
                    self.assertNotIn("2: def newest", new["observation"])
                    if scenario == "two_windows":
                        self.assertIn("3: # Contact __COCOON_", new["observation"])
                    self.assertEqual(new["calls_left"], old["calls_left"] - 1)
                    self.assertLessEqual(len((frontier.requests[2][1] + frontier.requests[2][2]).encode()), frontier.input_bytes)
                if scenario in {"current", "two_windows"}:
                    self.assertEqual(phases, ["public_probe", "public_probe_followup", "public_probe_followup_edit", "final_review"])
                    self.assertEqual(report.status, "verified")
                    self.assertEqual(report.verification["code"], 0)
                    self.assertEqual(report.frontier["calls"], 4)
                else:
                    self.assertNotEqual(report.status, "verified")
                    self.assertNotIn("return min(items)", (self.root / helper).read_text())
                    self.assertLessEqual(report.frontier["calls"], budget)

    def test_probe_followup_does_not_drop_the_contract_to_fit_an_inspection(self):
        path, helper = "dispatch/writer.py", "dispatch/revisions.py"
        revision = self.workspace.snapshot()
        main = {"kind": "read", "path": path, "start": 2}
        extra = {"kind": "read", "path": helper, "start": 2}
        evidence = PublicProbeResult("accepted", "rejected", (main,), "revision_conflict")
        outgoing, _, _ = public_probe_packet(self.workspace, evidence, _TASK, revision, revision, 4, 8000, None,
                                             system=PUBLIC_PROBE_RESUME_SYSTEM)
        self.assertIn("contract_excerpt", json.loads(outgoing))
        fit = extend_public_probe_packet(self.workspace, evidence, outgoing, [extra], revision, 3, 8000, None,
                                         system=PUBLIC_PROBE_RESUME_SYSTEM)
        self.assertIsNotNone(fit)
        expanded = json.loads(fit[0])
        del expanded["contract_excerpt"]
        truncated_bytes = len((PUBLIC_PROBE_RESUME_SYSTEM + json.dumps(expanded, ensure_ascii=False,
                                                                      separators=(",", ":"))).encode())
        self.assertIsNone(extend_public_probe_packet(self.workspace, evidence, outgoing, [extra], revision, 3,
                                                      truncated_bytes, None, system=PUBLIC_PROBE_RESUME_SYSTEM))

    def test_named_probe_combines_only_independently_reproduced_companions(self):
        path, helper = "dispatch/writer.py", "dispatch/revisions.py"
        primary, companion = "capacity", "revision_conflict"
        private_detail = "Private verifier body never belongs in the probe packet."
        primary_edit = {"path": path, "start": 2, "end": 2, "new": "ready = True"}
        companion_edit = {"path": helper, "start": 2, "end": 2, "new": "    return min(items)"}
        test = self
        for scenario in ("both_edits", "companion_unavailable", "companion_still_red"):
            with self.subTest(scenario=scenario):
                (self.root / path).write_text("from .encoding import default\nready = False\n")
                (self.root / helper).write_text("def newest(items):\n    return max(items)\n")
                original = self.workspace.snapshot()
                probes, pi_calls, schemas = [], [], []

                class CheckAndProbe:
                    def run(self, root, argv, **kwargs):
                        if argv[0] == "public-probe":
                            test.assertIs(kwargs.get("write"), False)
                            label = argv[1]
                            probes.append((label, Workspace(root).snapshot()))
                            reads = [{"path": path, "start": 2}]
                            if label == companion:
                                if scenario == "companion_unavailable":
                                    return CommandResult(1, "No independent reproduction.")
                                reads.append({"path": helper, "start": 2})
                                control, variant = "current_accepted", "revision_rejected"
                            else:
                                control, variant = "under_limit", "capacity_unchecked"
                            return CommandResult(0, json.dumps({"control": control, "variant": variant,
                                                               "reads": reads}))
                        if "ready = True" not in (root / path).read_text():
                            label = primary
                        elif "return min(items)" not in (root / helper).read_text():
                            label = companion
                        else:
                            return CommandResult(0, "passed")
                        return CommandResult(1, private_detail + f"\nAssertionError: Expected {label}")

                class PiRepair:
                    version = "fixture"

                    def repair(self, root, _task, _verification, initial, *, calls, **_kwargs):
                        pi_calls.append((calls, initial.code))
                        self.frontier.usage.calls += 1
                        revisions = root / helper
                        revisions.write_text(revisions.read_text().replace("return max", "return min"))
                        return SimpleNamespace(status="handoff", native_termination={}, read_selectors=())

                class CapturingFrontier(FrontierFixture):
                    def call(self, system, prompt, *, phase, **options):
                        schemas.append(options.get("format_schema"))
                        return super().call(system, prompt, phase=phase, **options)

                items = [primary_edit, companion_edit] if scenario == "both_edits" else [primary_edit]
                frontier = CapturingFrontier([{"action": "change", "items": items}, {"action": "finish"}])
                frontier.provider = "anthropic"
                pi = PiRepair()
                pi.frontier = frontier
                probe = PublicDiagnosticProbe(("public-probe",), diagnostics=(primary, companion), followup=True,
                                              companion_diagnostics=(companion,))
                report = Harness(CheckAndProbe(), frontier, WorkerFixture(), max_calls=5, vorace=True, profile="code",
                                 worker_policy="none", pi_repair=pi, public_probe=probe).run(
                                     self.root, _TASK, Verification(("verify",)))

                self.assertEqual(probes[:2], [(primary, original), (companion, original)])
                self.assertEqual([phase for phase, *_ in frontier.requests], ["public_probe", "review"])
                self.assertEqual(schemas[0], FOCUSED_EDIT_SCHEMA)
                self.assertEqual((report.status, report.verification["code"]), ("verified", 0))
                self.assertEqual(set(report.changes), {path, helper})
                _, system, outgoing = frontier.requests[0]
                self.assertLessEqual(len((system + outgoing).encode()), frontier.input_bytes)
                self.assertNotIn(private_detail, outgoing)
                packet = json.loads(outgoing)
                self.assertIn(primary, packet["verification"])
                self.assertIn("capacity_unchecked", packet["verification"])
                self.assertEqual(packet["observation"].count(f"{path}: Lines 2-2"), 1)
                first = report.frontier_phases[0]
                self.assertEqual(first["change_batch"], {"requested": len(items), "applied": len(items), "rejected": 0})
                if scenario == "companion_unavailable":
                    self.assertIsNone(first.get("companion_diagnostic"))
                    self.assertNotIn(companion, packet["verification"])
                    self.assertNotIn(helper, packet["observation"])
                else:
                    self.assertEqual(first["companion_diagnostic"], companion)
                    self.assertIn(companion, packet["verification"])
                    self.assertIn("revision_rejected", packet["verification"])
                    self.assertIn("2:     return max(items)", packet["observation"])
                if scenario == "both_edits":
                    self.assertEqual(probes, [(primary, original), (companion, original)])
                    self.assertEqual(first["check_after"], 0)
                    self.assertEqual(pi_calls, [])
                    self.assertEqual(report.frontier["calls"], 2)
                else:
                    self.assertEqual(first["check_after"], 1)
                    self.assertEqual(pi_calls, [(2, 1)])
                    self.assertEqual(report.frontier["calls"], 3)

    def test_public_probe_edit_that_passes_check_uses_a_separate_review_without_pi(self):
        frontier, pi_calls, report = self.run_with_public_probe("ready = True")
        self.assertEqual(pi_calls, [])
        self.assertEqual([phase for phase, *_ in frontier.requests], ["public_probe", "review"])
        self.assertIn("2: ready = False", frontier.requests[0][2])
        self.assertEqual(report.frontier["calls"], 2)
        self.assertIn("ready = True", frontier.requests[1][2])

    def test_public_probe_partial_edit_reaches_pi_and_consumes_one_call(self):
        frontier, pi_calls, report = self.run_with_public_probe("capacity = 8\nready = False")
        self.assertEqual([phase for phase, *_ in frontier.requests], ["public_probe", "review"])
        self.assertEqual(pi_calls, [(1, 1, "from .encoding import default\ncapacity = 8\nready = False\n", 1)])
        self.assertEqual(report.frontier["calls"], 3)
        self.assertEqual((self.root / "dispatch/writer.py").read_text(),
                         "from .encoding import default\ncapacity = 8\nready = True\n")

    def test_public_probe_rolls_back_an_oracle_crash_before_pi(self):
        frontier, pi_calls, report = self.run_with_public_probe("ready = None", runtime_failure=True)
        self.assertEqual([phase for phase, *_ in frontier.requests], ["public_probe", "review"])
        self.assertEqual(pi_calls, [(1, 1, "from .encoding import default\nready = False\n", 1)])
        self.assertEqual(report.frontier_phases[0]["probe_rollback_files"], 1)

    def test_public_probe_restores_an_edit_after_verification_transport_failure_or_timeout(self):
        path = self.root / "dispatch/writer.py"
        original = path.read_text()
        for failure in ("transport", "timeout"):
            with self.subTest(failure=failure):
                path.write_text(original)
                frontier, pi_calls, report = self.run_with_public_probe("ready = None", runtime_failure=True,
                                                                      verification_failure=failure)
                self.assertEqual([phase for phase, *_ in frontier.requests], ["public_probe", "review"])
                self.assertEqual(pi_calls, [(1, 1, original, 1)])
                self.assertEqual(report.frontier_phases[0]["probe_rollback_files"], 1)
                self.assertEqual(report.frontier_phases[0]["check_after"], 1)

    def test_public_probe_does_not_restore_over_a_concurrent_source_edit(self):
        frontier, pi_calls, report = self.run_with_public_probe("ready = None", runtime_failure=True,
                                                              concurrent_edit=True)
        self.assertEqual([phase for phase, *_ in frontier.requests], ["public_probe"])
        self.assertEqual(pi_calls, [])
        self.assertTrue(report.frontier_phases[0]["probe_rollback_failed"])
        self.assertIn("external = True", (self.root / "dispatch/writer.py").read_text())

    def test_invalid_or_stale_public_probe_does_not_consume_pi_budget(self):
        path = self.root / "dispatch/writer.py"
        original = path.read_text()
        variants = (("dispatch/test_control.py", False), ("dispatch/writer.py", True))
        for source, stale in variants:
            with self.subTest(source=source, stale=stale):
                path.write_text(original)
                frontier, pi_calls, report = self.run_with_public_probe(source=source, stale_source=stale)
                self.assertEqual([phase for phase, *_ in frontier.requests], ["review"])
                self.assertEqual(len(pi_calls), 1)
                budget, check, _, requests_before_pi = pi_calls[0]
                self.assertEqual((budget, check, requests_before_pi), (2, 1, 0))
                self.assertEqual(report.frontier["calls"], 2)

    def test_public_probe_rejects_an_edit_outside_its_numbered_window(self):
        source = self.root / "dispatch/writer.py"
        original = source.read_text()
        other_file = self.root / "dispatch/revisions.py"
        other_original = other_file.read_bytes()
        frontier, pi_calls, report = self.run_with_public_probe(
            "    return sorted(items)", edit_path="dispatch/revisions.py",
        )
        self.assertEqual([phase for phase, *_ in frontier.requests], ["public_probe", "review"])
        self.assertEqual(report.frontier_phases[0]["action"], "rejected")
        self.assertEqual(pi_calls, [(1, 1, original, 1)])
        self.assertEqual(other_file.read_bytes(), other_original)

    def test_followup_retains_complete_contract_and_current_edit_evidence(self):
        policy = "Apply the active rule to each eligible route.\n" * 34
        policy += f"Escalations use {_EMAIL}.\nPreserve the final fallback rule.\n"
        (self.root / "policy.md").write_text(policy)
        frontier = FrontierFixture([
            {"action": "inspect", "items": [
                {"kind": "read", "path": "dispatch/writer.py"},
                {"kind": "read", "path": "dispatch/cli.py"},
                {"kind": "read", "path": "dispatch/revisions.py"},
            ]},
            {"action": "change", "items": [
                {"path": "dispatch/writer.py", "start": 2, "end": 2, "new": "ready = True"},
            ]},
            {"action": "finish"},
        ])
        report = Harness(CheckFixture(), frontier, WorkerFixture(), max_calls=3, vorace=True, profile="code",
                         cocoon="full").run(self.root, _TASK, Verification(("verify",)))

        self.assertEqual(report.status, "verified")
        self.assertEqual([phase for phase, *_ in frontier.requests], ["work", "recovery", "final_review"])
        _, system, request = frontier.requests[1]
        packet = json.loads(request)
        contract, = packet["task_contracts"]
        self.assertRegex(contract, r"Escalations use __COCOON_[0-9a-f]+_\d+__\.")
        alias = contract.split("Escalations use ", 1)[1].split(".\n", 1)[0]
        self.assertEqual(contract, "policy.md\n" + policy.replace(_EMAIL, alias))
        self.assertLessEqual(len((system + request).encode()), frontier.input_bytes)
        self.assertNotIn(_EMAIL, request)
        self.assertIn("2: ready = False", packet["observation"])
        self.assertEqual(packet["inspection_receipt"]["shown_count"], 3)
        self.assertNotIn("code_dependency_handoff", report.frontier_phases[1])
        self.assertEqual(report.frontier_phases[1]["retained_contracts"], 1)

    def test_retention_rejects_stale_unmasked_private_and_oversized_contracts(self):
        path = self.root / "policy.md"
        policy = "Apply the active rule to each eligible route.\n" * 34
        packet = {"task": _TASK, "verification": _DIAGNOSTIC, "observation": "An exact numbered source window."}
        prompt = json.dumps(packet, separators=(",", ":"))

        path.write_text(policy)
        initial = self.workspace.snapshot()
        self.assertEqual(retain_work_contracts(self.workspace, prompt, _TASK, initial, initial,
                                               available=len(prompt.encode()) + 100), (prompt, 0))

        path.write_text("An unrelated contract revision.\n")
        for checked in (initial, self.workspace.snapshot()):
            self.assertEqual(retain_work_contracts(self.workspace, prompt, _TASK, initial, checked,
                                                   available=6000), (prompt, 0))

        path.write_text(policy + f"Escalations use {_EMAIL}.\n")
        current = self.workspace.snapshot()
        self.assertEqual(retain_work_contracts(self.workspace, prompt, _TASK, current, current,
                                               available=6000), (prompt, 0))

    def test_contract_uses_automatic_excerpt_space_without_removing_requested_reads(self):
        policy = "Apply each routing rule before writing the report.\n" * 32
        (self.root / "policy.md").write_text(policy)
        manifest = self.workspace.snapshot()
        read = "read dispatch/writer.py\n2: ready = False"
        receipt = {"shown_count": 1}
        packet = {"task": _TASK, "verification": _DIAGNOSTIC, "inspection_receipt": receipt,
                  "observation": read + "\nSpider-selected source for the failed check:\n" + "sample\n" * 240}
        prompt = json.dumps(packet, separators=(",", ":"))
        fitted, count = retain_work_contracts(self.workspace, prompt, _TASK, manifest, manifest, available=2200)
        self.assertEqual(count, 1)
        self.assertLessEqual(len(fitted.encode()), 2200)
        request = json.loads(fitted)
        self.assertEqual(request["observation"], read)
        self.assertEqual(request["inspection_receipt"], receipt)
        self.assertEqual(request["verification"], _DIAGNOSTIC)
        self.assertEqual(request["task_contracts"], ["policy.md\n" + policy])

    def test_falls_back_when_the_complete_group_exceeds_the_request_budget(self):
        (self.root / "policy.md").write_text("Apply the existing branch rules for every route.\n" * 63)
        frontier = FrontierFixture([{"action": "stop"}], input_bytes=4100)
        report = Harness(CheckFixture(), frontier, WorkerFixture(), max_calls=4, vorace=True, profile="code").run(
            self.root, _TASK, Verification(("verify",)),
        )

        self.assertNotIn("code_dependency_handoff", report.frontier_phases[0])
        self.assertEqual(json.loads(frontier.requests[0][2])["verification"], _DIAGNOSTIC)
        self.assertIn("+mode = 2", json.loads(frontier.requests[0][2])["patch"])

    def test_broad_import_graph_keeps_a_linked_chain_within_the_request_budget(self):
        source = self.root / "dispatch"
        (self.root / "policy.md").write_text("Apply the existing branch rules for every route.\n" * 53)
        (source / "windows.py").write_text("from .limits import cap\n\ndef merge(items):\n    return sorted(items)[:cap]\n")
        (source / "limits.py").write_text("cap = 2\n")
        (source / "revisions.py").write_text("# Preserve the public revision behavior.\n" * 58 + "value = 1\n")
        manifest = self.workspace.snapshot()
        selected = code_dependency_paths(self.workspace, manifest, _TASK, ("dispatch/plan.py",), _MAP)
        self.assertEqual(selected[:4], ("policy.md", "dispatch/plan.py", "dispatch/windows.py", "dispatch/limits.py"))
        self.assertIn("dispatch/revisions.py", selected)

        frontier = FrontierFixture([{"action": "stop"}], input_bytes=8000)
        report = Harness(CheckFixture(), frontier, WorkerFixture(), max_calls=4, vorace=True, profile="code").run(
            self.root, _TASK, Verification(("verify",)),
        )
        _, system, first = frontier.requests[0]
        packet = json.loads(first)
        self.assertLessEqual(len((system + first).encode()), frontier.input_bytes)
        self.assertIn("Other dependencies may require inspection", system)
        self.assertIn("dispatch/limits.py\ncap = 2\n", packet["small_files"])
        self.assertNotIn("dispatch/revisions.py\n", packet["small_files"])
        self.assertIn("dispatch/writer.py\n", packet["small_files"])
        self.assertEqual(packet["task"], _TASK)
        self.assertEqual(packet["verification"], _DIAGNOSTIC)
        self.assertIn("+mode = 2", packet["patch"])
        self.assertEqual(report.frontier_phases[0]["code_dependency_handoff"], 6)

    def test_does_not_promote_a_rule_edited_by_the_worker(self):
        class RuleEditingWorker(WorkerFixture):
            def run(self, worker, root, instruction, **options):
                result = super().run(worker, root, instruction, **options)
                if worker == "tarantula":
                    (root / "policy.md").write_text("Different procedure.\n")
                return result

        frontier = FrontierFixture([{"action": "stop"}])
        report = Harness(CheckFixture(), frontier, RuleEditingWorker(), max_calls=4, vorace=True,
                         profile="code").run(self.root, _TASK, Verification(("verify",)))
        self.assertNotIn("code_dependency_handoff", report.frontier_phases[0])

    def test_first_work_packet_includes_the_small_package_and_contract(self):
        (self.root / "outside.py").unlink()
        (self.root / "dispatch/unmapped.py").write_text("active = True\n")
        frontier = FrontierFixture([{"action": "stop"}])
        report = Harness(CheckFixture(), frontier, WorkerFixture(), max_calls=4, vorace=True,
                         profile="code", cocoon="full").run(self.root, _TASK, Verification(("verify",)))

        _, system, first = frontier.requests[0]
        packet = json.loads(first)
        self.assertIn("Check the contract across files", system)
        self.assertIn("dispatch/unmapped.py\nactive = True", packet["small_files"])
        self.assertIn("policy.md\nQuestions go to", packet["small_files"])
        self.assertNotIn(_EMAIL, first)
        self.assertNotIn("test_control.py\nguard", packet["small_files"])
        self.assertEqual(packet["verification"], _DIAGNOSTIC)
        self.assertIn("+mode = 2", packet["patch"])
        self.assertLessEqual(len((system + first).encode()), frontier.input_bytes)
        self.assertEqual(report.frontier_phases[0]["code_package_handoff"], 9)

    def test_oversized_package_reuses_the_existing_dependency_handoff(self):
        (self.root / "outside.py").unlink()
        (self.root / "dispatch/unmapped.py").write_text("# " + "x" * 5300)
        frontier = FrontierFixture([{"action": "stop"}])
        report = Harness(CheckFixture(), frontier, WorkerFixture(), max_calls=4, vorace=True,
                         profile="code").run(self.root, _TASK, Verification(("verify",)))

        self.assertNotIn("code_package_handoff", report.frontier_phases[0])
        self.assertIn("code_dependency_handoff", report.frontier_phases[0])

    def test_followup_keeps_the_unchanged_sources_after_an_edit_expands_the_package(self):
        (self.root / "outside.py").unlink()
        frontier = FrontierFixture([
            {"action": "change", "items": [{"path": "dispatch/plan.py", "old": "mode = 2",
                                           "new": "mode = 3\n" + "# padding\n" * 540}]},
            {"action": "stop"},
        ])
        frontier.provider, frontier.model = "anthropic", "claude-haiku-5-5"
        report = Harness(CheckFixture(), frontier, WorkerFixture(), max_calls=4, vorace=True,
                         profile="code").run(self.root, _TASK, Verification(("verify",)))

        self.assertEqual(report.frontier_phases[0]["change_batch"]["applied"], 1)
        self.assertEqual(frontier.light_replies, [True, False])
        self.assertIs(report.frontier_phases[0]["adaptive_thinking"], False)
        _, system, followup = frontier.requests[1]
        packet = json.loads(followup)
        self.assertIn("unchanged Python files", system)
        self.assertIn("dispatch/writer.py\n", packet["small_files"])
        self.assertNotIn("dispatch/plan.py\n", packet["small_files"])
        self.assertIn("policy.md\n", packet["small_files"])
        self.assertEqual(packet["verification"], _DIAGNOSTIC)
        self.assertIn("+mode = 3", packet["patch"])
        self.assertLessEqual(len((system + followup).encode()), frontier.input_bytes)

    def test_rejects_stale_or_redacted_dependency_bytes_after_path_selection(self):
        for mutation in ("replacement = 'new revision'\n", 'password = "an-invented-value"\n'):
            with self.subTest(mutation=mutation):
                path = self.root / "dispatch/encoding.py"
                path.write_text("default = 'utf-8'\n")
                checked = self.workspace.snapshot()
                paths = code_dependency_paths(self.workspace, checked, _TASK, ("dispatch/plan.py",), _MAP)
                self.assertIn("dispatch/encoding.py", paths)
                path.write_text(mutation)
                if mutation.startswith("password"):
                    checked = self.workspace.snapshot()
                result = fit_work_handoff(
                    self.workspace, {"task": _TASK, "observation": ()}, {"observation": 1600}, 6500,
                    paths, paths, _DIAGNOSTIC, shrink_first=("small_files",), source_limit=5200,
                    expected_digests=checked,
                )
                self.assertIsNone(result)

    def test_first_wide_code_review_keeps_the_exact_cited_contracts_inside_the_budget(self):
        (self.root / "outside.py").unlink()
        for name in ("dispatch/queue.py", "dispatch/segments.py", "dispatch/monitor.py"):
            (self.root / name).write_text("enabled = True\n")
        docs = self.root / "docs"
        docs.mkdir()
        policy = "Apply the current rule to each eligible dispatch route.\n" * 50 + f"Questions go to {_EMAIL}.\n"
        sequence = "Review the completed route in its original dispatch order.\n" * 8
        (self.root / "policy.md").write_text(policy)
        (docs / "sequence.txt").write_text(sequence)
        (docs / "unrequested.md").write_text("Keep this unrelated source out of the review.\n")
        (docs / "test_control.md").write_text("Protected contract if no test edits were authorized.\n")
        task = f"{_TASK} Follow `docs/sequence.txt`. Preserve `docs/*` and `docs/test_control.md`."
        path = "dispatch/writer.py"
        original = ("from .encoding import default\n" + "# Keep this adapter in the existing route order.\n" * 90
                    + "ready = False\n")

        class PiRepair:
            version = "fixture"

            def repair(self, root, *_args, **_kwargs):
                self.frontier.usage.calls += 1
                (root / path).write_text(original.replace("ready = False", "ready = True"))
                return SimpleNamespace(status="handoff", native_termination={}, read_selectors=())

        for cocoon in ("false", "full"):
            with self.subTest(cocoon=cocoon):
                (self.root / path).write_text(original)
                before = self.workspace.snapshot()
                actions = [{"action": "finish"}]
                pi = None
                if cocoon == "false":
                    pi = PiRepair()
                else:
                    actions.insert(0, {"action": "change", "items": [
                        {"path": path, "old": "ready = False", "new": "ready = True"},
                    ]})
                frontier = FrontierFixture(actions)
                if pi is not None:
                    frontier.provider = "anthropic"
                    pi.frontier = frontier
                report = Harness(CheckFixture(), frontier, WorkerFixture(), max_calls=4, vorace=True, profile="code",
                                 cocoon=cocoon, worker_policy="none", pi_repair=pi).run(
                                     self.root, task, Verification(("verify",)))

                self.assertEqual(report.status, "verified")
                self.assertEqual(report.verification["code"], 0)
                self.assertEqual(report.changes, [path])
                self.assertEqual([phase for phase, *_ in frontier.requests],
                                 ["review"] if pi else ["direct_work", "review"])
                _, system, request = frontier.requests[-1]
                packet = json.loads(request)
                self.assertEqual(packet["task"], task)
                sources = packet["small_files"]
                expected_policy = policy
                if cocoon == "full":
                    alias = re.search(r"__COCOON_[0-9a-f]+_\d+__", sources)
                    self.assertIsNotNone(alias)
                    expected_policy = policy.replace(_EMAIL, alias.group())
                    self.assertNotIn(_EMAIL, request)
                self.assertIn("policy.md\n" + expected_policy, sources)
                self.assertIn("docs/sequence.txt\n" + sequence, sources)
                self.assertNotIn("docs/unrequested.md", request)
                self.assertNotIn("Protected contract if no test edits were authorized", request)
                self.assertNotIn("protected test detail", request)
                self.assertIn("+ready = True", packet["patch"])
                self.assertNotIn(path + "\n", sources)
                self.assertEqual(packet["uncovered_files"], 0)
                self.assertEqual(report.frontier_phases[-1]["code_review_contracts"], 2)
                self.assertLessEqual(len((system + request).encode()), frontier.input_bytes)
                after = self.workspace.snapshot()
                self.assertEqual(after, before | {path: after[path]})
                self.assertNotEqual(after[path], before[path])

    def test_review_includes_current_package_rules_and_exact_original_lines(self):
        (self.root / "outside.py").unlink()
        (self.root / "unrequested.md").write_text("Keep this unrelated source out of the compact review.\n")
        frontier = FrontierFixture([
            {"action": "change", "items": [{"path": "dispatch/writer.py", "old": "ready = False",
                                           "new": "ready = True"}]},
            {"action": "finish"},
        ])
        report = Harness(CheckFixture(), frontier, WorkerFixture(), max_calls=4, vorace=True,
                         profile="code", cocoon="full").run(self.root, _TASK, Verification(("verify",)))

        phase, system, request = frontier.requests[-1]
        packet = json.loads(request)
        self.assertEqual((report.status, phase), ("verified", "review"))
        self.assertEqual(packet["task"], _TASK)
        self.assertEqual(packet["prior_hunks"]["dispatch/writer.py"], [[2, 1, ["ready = False"]]])
        self.assertIn("dispatch/writer.py\nfrom .encoding import default\nready = True", packet["small_files"])
        self.assertIn("policy.md\nQuestions go to", packet["small_files"])
        self.assertNotIn("unrequested.md", request)
        self.assertNotIn(_EMAIL, request)
        self.assertNotIn("test_control.py", request)
        self.assertLessEqual(len((system + request).encode()), frontier.input_bytes)
        self.assertFalse(frontier.light_replies[-1])

    def test_final_code_review_keeps_the_same_rules_and_hunks_after_an_inspection(self):
        (self.root / "outside.py").unlink()
        (self.root / "queue-notes.txt").write_text("Inspect the confirmed route.\n")
        frontier = FrontierFixture([
            {"action": "change", "items": [{"path": "dispatch/writer.py", "old": "ready = False",
                                           "new": "ready = True"}]},
            {"action": "inspect", "items": [{"kind": "read", "path": "queue-notes.txt"}]},
            {"action": "finish"},
        ])
        report = Harness(CheckFixture(), frontier, WorkerFixture(), max_calls=3, vorace=True,
                         profile="code", cocoon="full").run(self.root, _TASK, Verification(("verify",)))
        self.assertEqual(report.status, "verified")
        first = json.loads(frontier.requests[1][2])
        phase, system, prompt = frontier.requests[-1]
        packet = json.loads(prompt)
        self.assertEqual(phase, "final_review")
        self.assertEqual(packet["prior_hunks"], first["prior_hunks"])
        self.assertIn("policy.md\nQuestions go to", packet["small_files"])
        self.assertIn("dispatch/writer.py\nfrom .encoding import default\nready = True", packet["small_files"])
        self.assertIn("queue-notes.txt: Lines 1-1 of 1.\n1: Inspect the confirmed route.", packet["evidence"])
        self.assertNotIn(_EMAIL, prompt)
        self.assertLessEqual(len((system + prompt).encode()), frontier.input_bytes)

    def test_review_packet_rejects_a_rule_changed_after_check_and_a_smaller_cap(self):
        (self.root / "outside.py").unlink()
        path = self.root / "dispatch/writer.py"
        original = path.read_text().splitlines()
        before = self.workspace.snapshot()
        path.write_text("\n".join([*original[:1], "ready = True"]) + "\n")
        changes = ["dispatch/writer.py"]
        checked = self.workspace.snapshot()
        args = (self.workspace, _TASK, {changes[0]: original}, before, checked, changes)
        self.assertIsNotNone(fit_code_package_review(*args, calls_left=3, input_bytes=8000, masker=None))
        self.assertIsNone(fit_code_package_review(*args, calls_left=3, input_bytes=650, masker=None))
        (self.root / "policy.md").write_text("The rule changed after the check.\n")
        self.assertIsNone(fit_code_package_review(*args, calls_left=3, input_bytes=8000, masker=None))
        wide_request, _ = fit_wide_review(self.workspace, {changes[0]: original}, before, changes,
                                          {"task": _TASK}, {}, 8000, inputs=("policy.md",), input_digests=checked)
        self.assertNotIn("policy.md\n", json.loads(wide_request)["small_files"])
        self.assertNotIn("The rule changed after the check.", wide_request)

    def test_focused_rule_requires_the_original_contract_and_exact_diagnostic_term(self):
        policy = self.root / "policy.md"
        policy.write_text("Finish reconciliation.\n\nReturn event_collision for a conflicting replay.\n"
                          "Keep exact duplicates valid.\n\nSort the receipts.\n")
        before = self.workspace.snapshot()
        failure = 'Traceback\nAssertionError: Expected an event_collision rejection'

        self.assertEqual(focused_rule_excerpt(self.workspace, before, before, _TASK, failure),
                         "policy.md\nReturn event_collision for a conflicting replay.\nKeep exact duplicates valid.")
        self.assertEqual(focused_rule_excerpt(self.workspace, before, before, _TASK,
                                              failure.replace("event_collision", "event_collision_detail")), "")
        policy.write_text("Return event_collision for every replay.\n")
        self.assertEqual(focused_rule_excerpt(self.workspace, before, self.workspace.snapshot(), _TASK, failure), "")

    def test_only_proven_and_unambiguous_relative_imports_are_selected(self):
        plan = self.root / "dispatch/plan.py"
        plan.write_text("from .windows import merge\nfrom .unmarked.child import value\n"
                        "from .ambiguous import value\nfrom ..outside import label\n")
        for name in ("unmarked", "ambiguous"):
            (self.root / "dispatch" / name).mkdir()
        (self.root / "dispatch/unmarked/child.py").write_text("value = 1\n")
        (self.root / "dispatch/ambiguous/__init__.py").write_text("value = 1\n")
        (self.root / "dispatch/ambiguous.py").write_text("value = 1\n")
        paths = code_dependency_paths(self.workspace, self.workspace.snapshot(), _TASK, ("dispatch/plan.py",), ())
        self.assertEqual(paths, ("policy.md", "dispatch/plan.py", "dispatch/windows.py"))


if __name__ == "__main__":
    unittest.main()
