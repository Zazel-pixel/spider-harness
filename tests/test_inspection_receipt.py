import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from mygalia.harness import (
    Harness, Verification, focused_entrypoint_reads, focused_import_reads, supplement_focused_reads,
)
from mygalia.models import Usage
from mygalia.sandbox import CommandResult
from mygalia.workers import WorkerReport
from mygalia.workspace import Workspace


class ReadingFrontier:
    input_bytes = 8000

    def __init__(self, actions):
        self.usage = Usage()
        self.actions = iter(actions)
        self.packets = []
        self.schemas = []

    def call(self, system, prompt, **kwargs):
        if len(system.encode()) + len(prompt.encode()) > self.input_bytes:
            raise AssertionError("Prompt exceeded its byte cap")
        packet = json.loads(prompt)
        self.packets.append(packet)
        self.schemas.append(kwargs.get("format_schema"))
        self.usage.calls += 1
        self.usage.input += len(prompt)
        action = next(self.actions)
        return json.dumps(action(packet) if callable(action) else action)


class NoChanges:
    def run(self, worker, *args, **kwargs):
        return WorkerReport(worker, 0, {"files": []}, Usage())

    @staticmethod
    def verify(*args, **kwargs):
        return CommandResult(1, "The output still requires reconciliation.")


def inspect(*paths):
    return {"action": "inspect", "items": [{"kind": "read", "path": path} for path in paths]}


class InspectionReceiptTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def run_case(self, *actions, cocoon="false"):
        frontier = ReadingFrontier(actions)
        local = NoChanges()

        class FakeSandbox:
            run = local.verify

        report = Harness(FakeSandbox(), frontier, local, max_calls=8, vorace=True, cocoon=cocoon).run(
            self.root, "Reconcile the records.", Verification(("check",)),
        )
        self.assertEqual(report.status, "stopped")
        return frontier.packets, report

    def test_receipt_prioritizes_held_read_and_resumes_after_complete_lines(self):
        names = ("terms.txt", "entries.txt", "schedule.txt")
        for index, name in enumerate(names):
            rows = ["row-%02d-%02d %s" % (index, row, name[0] * 83) for row in range(1, 41)]
            (self.root / name).write_text("\n".join(rows) + "\n")

        def replay_pending(packet):
            receipt = packet["inspection_receipt"]
            self.assertEqual([span["path"] for span in receipt["shown"]], list(names[:2]))
            self.assertEqual([span["path"] for span in receipt["pending"]], [names[2]])
            self.assertNotIn("row-02-", packet["observation"])
            self.assertEqual(receipt["resume"]["start"], receipt["shown"][0]["end"] + 1)
            return inspect(names[0])

        def resume_terms(packet):
            receipt = packet["inspection_receipt"]
            self.assertFalse(receipt["pending"])
            self.assertEqual(receipt["withheld_count"], 1)
            self.assertEqual(receipt["shown"][0]["path"], names[2])
            self.assertIn("row-02-01", packet["observation"])
            self.assertNotIn("row-01-01", packet["observation"])
            old_end = next(span["end"] for span in receipt["shown"] if span["path"] == names[0])
            return {"action": "inspect", "items": [{"kind": "read", "path": names[0], "start": old_end + 1}]}

        opened = []
        original_read = Workspace.read

        def record_read(workspace, path, start, **kwargs):
            opened.append((path, start))
            return original_read(workspace, path, start, **kwargs)

        with patch.object(Workspace, "read", new=record_read):
            packets, result = self.run_case(inspect(*names), replay_pending, resume_terms, {"action": "stop"})
        first = packets[1]["inspection_receipt"]
        replayed = packets[2]["inspection_receipt"]
        final = packets[3]["inspection_receipt"]
        self.assertEqual(opened, [(name, None) for name in names] + [(names[0], first["resume"]["start"])])
        self.assertIn(names[2], [span["path"] for span in replayed["shown"]])
        self.assertEqual(final["resume"]["path"], names[0])
        self.assertGreater(final["resume"]["start"], first["resume"]["start"])
        self.assertEqual(result.frontier_phases[1]["inspection_visibility"],
                         {"shown": 2, "new": 2, "pending_text": 1})
        self.assertEqual(result.frontier_phases[2]["inspection_visibility"],
                         {"shown": 2, "new": 1, "pending_text": 0})

    def test_missing_path_suggests_only_matching_project_paths_as_new_evidence(self):
        candidate = "planning/revisions.py"
        for folder in ("planning", ".ssh"):
            (self.root / folder).mkdir()
            (self.root / folder / "revisions.py").write_text("revision = 2\n")

        def find_confirmed_path(packet):
            self.assertIn(candidate, packet["observation"])
            self.assertNotIn(".ssh", packet["observation"])
            self.assertNotIn("revision = 2", packet["observation"])
            return inspect(candidate)

        packets, report = self.run_case(inspect("revisions.py"), find_confirmed_path, {"action": "stop"})
        self.assertIn("revision = 2", packets[2]["observation"])
        self.assertEqual(report.frontier_phases[1]["inspection_visibility"]["new"], 1)

    def test_shortened_line_does_not_count_as_complete_or_create_a_forward_cursor(self):
        (self.root / "records.txt").write_text("START " + "x" * 1400 + "\nnext line\n")
        packets, report = self.run_case(inspect("records.txt"), {"action": "stop"})
        receipt = packets[1]["inspection_receipt"]
        self.assertEqual(receipt["shown"], [
            {"path": "records.txt", "start": 1, "end": 1, "abbreviated_line": True},
        ])
        self.assertNotIn("resume", receipt)
        self.assertIn("Long line abbreviated.", packets[1]["observation"])
        self.assertNotIn("next line", packets[1]["observation"])
        self.assertEqual(report.frontier_phases[1]["inspection_visibility"]["new"], 0)

    def test_new_reads_take_priority_over_duplicates_in_an_oversized_batch(self):
        names = ("first.py", "second.py", "third.py", "fourth.py", "fifth.py")
        for index, name in enumerate(names):
            (self.root / name).write_text(f"evidence_{index} = True\n")
        request = inspect(names[0], names[0], names[1], names[3], names[4])
        request["items"][1]["start"] = 1

        packets, report = self.run_case(inspect(*names[:3]), request, {"action": "stop"})

        self.assertIn("evidence_3 = True", packets[2]["observation"])
        self.assertIn("evidence_4 = True", packets[2]["observation"])
        self.assertEqual(report.frontier_phases[1]["inspection_batch"], {
            "requested": 5, "processed": 3, "deferred": 1, "rejected": False, "duplicates": 1,
        })

    def test_overlapping_numbered_read_counts_only_if_it_adds_a_line(self):
        path = "rules.py"
        (self.root / path).write_text("mode = 1\nlimit = 2\nextra = 3\n")
        overlap = inspect(path)
        overlap["items"][0]["start"] = 2
        final_overlap = inspect(path)
        final_overlap["items"][0]["start"] = 3

        packets, report = self.run_case(inspect(path), overlap, final_overlap, final_overlap, {"action": "stop"})

        self.assertEqual(report.frontier_phases[1]["inspection_visibility"]["new"], 1)
        self.assertEqual(report.frontier_phases[2]["inspection_visibility"]["new"], 0)
        self.assertIn("rules.py: Lines 2-3 of 3.\n2: limit = 2", packets[2]["observation"])
        self.assertEqual(report.frontier_phases[3]["inspection_visibility"]["new"], 0)
        self.assertEqual(report.frontier_phases[4]["request_phase"], "recovery")

    def test_new_revision_can_deliver_the_same_numbered_range_again(self):
        path = "rules.py"
        (self.root / path).write_text("mode = 1\nlimit = 2\n")
        change = {"action": "change", "items": [{"path": path, "old": "limit = 2", "new": "limit = 3"}]}

        packets, report = self.run_case(inspect(path), change, inspect(path), {"action": "stop"})

        self.assertEqual(report.frontier_phases[1]["inspection_visibility"]["new"], 1)
        self.assertEqual(report.frontier_phases[3]["inspection_visibility"]["new"], 1)
        self.assertIn("2: limit = 3", packets[3]["observation"])
        self.assertNotIn("2: limit = 2", packets[3]["observation"])

    def test_masked_source_counts_when_actually_transmitted_with_aliases(self):
        path = "rules.py"
        address = "reviewer@example.test"
        (self.root / path).write_text(f'owner = "{address}"\nlimit = 2\n')
        overlap = inspect(path)
        overlap["items"][0]["start"] = 2

        packets, report = self.run_case(inspect(path), overlap, {"action": "stop"}, cocoon="partial")

        self.assertNotIn(address, packets[1]["observation"])
        self.assertIn("__COCOON_", packets[1]["observation"])
        self.assertEqual(report.frontier_phases[1]["inspection_visibility"]["new"], 1)
        self.assertEqual(report.frontier_phases[2]["inspection_visibility"]["new"], 0)

    def test_large_code_workspace_keeps_focused_reads_together_for_a_verified_line_edit(self):
        fixtures = {
            "previous.py": "old_context_marker = True\n",
            "ledger.py": "name = 'ledger'\nlimit = 1\nresult = limit\n",
            "policy.py": "name = 'policy'\nexpected_limit = 2\n",
            "rounding.py": "name = 'rounding'\nscale = 100\n",
            "history.py": "previous_limit = 1\n",
        }
        for index in range(12):
            fixtures[f"module_{index}.py"] = f"module_number = {index}\n"
        for path, source in fixtures.items():
            (self.root / path).write_text(source)

        class Check:
            def __init__(self):
                self.results = []

            def run(self, root, *_args, **_kwargs):
                lines = (root / "ledger.py").read_text().splitlines()
                code = int(lines[1] != "limit = 2")
                self.results.append(code)
                return CommandResult(code, "AssertionError: Expected corrected settlement limit" if code else "Passed")

        focused = {"action": "inspect", "items": [
            {"kind": "read", "path": "ledger.py", "start": 2},
            {"kind": "read", "path": "policy.py", "match": "expected_limit"},
            {"kind": "read", "path": "rounding.py", "start": 2},
        ]}

        def edit_from_evidence(packet):
            evidence = "\n".join([packet["observation"], *packet.get("repair_context", ())])
            self.assertIn("ledger.py: Lines 2-3 of 3.\n2: limit = 1\n3: result = limit", evidence)
            self.assertIn("policy.py: Lines 2-2 of 2.\n2: expected_limit = 2", evidence)
            self.assertIn("rounding.py: Lines 2-2 of 2.\n2: scale = 100", evidence)
            self.assertIn("history.py: Lines 1-1 of 1.\n1: previous_limit = 1", evidence)
            self.assertNotIn("old_context_marker", evidence)
            return {"action": "change", "items": [
                {"path": "ledger.py", "start": 2, "end": 2, "new": "limit = 2"},
            ]}

        repeated = inspect("previous.py")
        frontier = ReadingFrontier([repeated, repeated, repeated, repeated, focused,
                                    {"action": "stop", "summary": "Need history.py to check the previous limit."},
                                    edit_from_evidence, {"action": "finish"}])
        check = Check()
        harness = Harness(check, frontier, NoChanges(), max_calls=9, vorace=True, profile="code", worker_policy="none")
        report = harness.run(self.root, "Correct the settlement limit in the ledger.", Verification(("check",)))

        requests = [index for index, turn in enumerate(report.frontier_phases) if turn.get("focused_inspection")]
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(report.frontier_phases[request]["action"], "inspect")
        blocker = report.frontier_phases[request + 1]
        self.assertEqual(blocker["focused_recovery_reads"], 3)
        self.assertTrue(blocker["focused_blocker_read"])
        recovery = report.frontier_phases[request + 2]
        self.assertEqual(recovery["focused_recovery_reads"], 4)
        self.assertEqual(recovery["change_batch"]["applied"], 1)
        self.assertEqual(report.changes, ["ledger.py"])
        self.assertEqual((self.root / "ledger.py").read_text(), "name = 'ledger'\nlimit = 2\nresult = limit\n")
        self.assertEqual((check.results[0], check.results[-1]), (1, 0))
        self.assertEqual(report.verification["code"], 0)
        self.assertEqual(report.status, "verified")

    def test_small_code_workspace_recovers_missing_source_before_edit_and_review(self):
        (self.root / "ledger.py").write_text("name = 'ledger'\nlimit = 1\n")
        (self.root / "policy.py").write_text("# policy\nexpected_limit = 2\n")

        class Check:
            def run(self, root, *_args, **_kwargs):
                correct = "limit = 2\n" in (root / "ledger.py").read_text()
                return CommandResult(int(not correct), "" if correct else "AssertionError: Incorrect limit")

        def change(packet):
            self.assertIn("policy.py: Lines 2-2 of 2.\n2: expected_limit = 2", packet["observation"])
            self.assertIn("ledger.py: Lines 1-2 of 2.\n1: name = 'ledger'\n2: limit = 1", packet["observation"])
            self.assertIn("AssertionError: Incorrect limit", packet["verification"])
            return {"action": "change", "items": [{"path": "ledger.py", "start": 2, "end": 2, "new": "limit = 2"}]}

        frontier = ReadingFrontier([
            inspect("ledger.py"), {"action": "stop", "summary":
                                    "I can see policy.py lines 1-1. I need to read policy.py from line 2."},
            change, {"action": "finish"},
        ])
        report = Harness(Check(), frontier, NoChanges(), max_calls=4, vorace=True, profile="code",
                         worker_policy="none").run(self.root, "Correct the ledger limit.", Verification(("check",)))
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.events, ["inspect", "stop", "change", "finish"])
        self.assertEqual(report.frontier_phases[1]["work_blocker_reads"], 1)
        self.assertEqual(report.frontier_phases[2]["line_edit_requests"], 1)
        self.assertEqual(report.frontier_phases[3]["phase"], "review")

    def test_blocker_read_needs_room_and_unambiguous_workspace_evidence(self):
        for folder in ("current", "legacy"):
            (self.root / folder).mkdir()
            (self.root / folder / "policy.py").write_text("expected_limit = 2\n")

        class RedCheck:
            run = staticmethod(NoChanges.verify)

        for count, path in ((4, "policy.py"), (2, "current/policy.py")):
            with self.subTest(count=count, path=path):
                reader = ReadingFrontier([{"action": "stop", "summary": f"I need to read {path}."}])
                report = Harness(RedCheck(), reader, NoChanges(), max_calls=count, vorace=True, profile="code",
                                 worker_policy="none").run(self.root, "Correct the limit.",
                                                           Verification(("check",)))
                self.assertEqual(report.status, "stopped")
                self.assertEqual(report.frontier["calls"], 1)
                self.assertNotIn("work_blocker_reads", report.frontier_phases[0])

    def test_invalid_focused_action_retries_same_evidence_once(self):
        (self.root / "ledger.py").write_text("limit = 1\n")
        for index in range(16):
            (self.root / f"module_{index}.py").write_text(f"module_number = {index}\n")

        class Check:
            def run(self, root, *_args, **_kwargs):
                correct = (root / "ledger.py").read_text() == "limit = 2\n"
                return CommandResult(int(not correct), "Passed" if correct else "AssertionError: Incorrect limit")

        repeated = inspect("module_0.py")
        focused = {"action": "inspect", "items": [{"kind": "read", "path": "ledger.py", "start": 1}]}
        invalid = {"action": "change", "items": [{"path": "ledger.py", "old": "limit = 1", "new": "limit = 2"}]}
        edit = {"action": "change", "items": [{"path": "ledger.py", "start": 1, "end": 1, "new": "limit = 2"}]}
        frontier = ReadingFrontier([repeated] * 4 + [focused, invalid, edit, {"action": "finish"}])
        report = Harness(Check(), frontier, NoChanges(), max_calls=9, vorace=True,
                         profile="code", worker_policy="none").run(
            self.root, "Correct the ledger limit.", Verification(("check",)),
        )

        self.assertEqual((report.status, report.verification["code"]), ("verified", 0))
        self.assertTrue(report.frontier_phases[5]["focused_response_retry"])
        self.assertEqual(frontier.packets[5]["observation"], frontier.packets[6]["observation"])
        self.assertIsNotNone(frontier.schemas[5])
        retry_schema = frontier.schemas[6]["properties"]
        self.assertEqual(retry_schema["action"]["enum"], ["change", "stop"])
        self.assertEqual(retry_schema["items"]["items"]["required"], ["path", "start", "end", "new"])

    def test_one_focused_request_adds_two_exact_windows_before_edit_and_review(self):
        address = "reviewer@example.test"
        fixtures = {
            "previous.py": "old_context_marker = True\n",
            "ledger.py": "limit = 1\n",
            "policy.py": f'owner = "{address}"\n',
            "history.py": "history_header = True\nprevious_limit = 1\n",
            "ownership.py": f'ownership_header = True\nprior_owner = "{address}"\n',
            "RULES.md": "# Contract\n\nOn revision_conflict require the new limit and its recorded predecessor.\n",
        }
        for index in range(12):
            fixtures[f"module_{index}.py"] = f"module_number = {index}\n"
        for path, source in fixtures.items():
            (self.root / path).write_text(source)

        class Check:
            @staticmethod
            def run(root, *_args, **_kwargs):
                ledger = (root / "ledger.py").read_text()
                history = (root / "history.py").read_text()
                green = ledger == "limit = 2\n" and history.endswith("previous_limit = 2\n")
                return CommandResult(0 if green else 1, "Passed" if green else "AssertionError: revision_conflict")

        def request_missing(packet):
            original.append(packet)
            label = next(line.split('"')[1] for line in packet["observation"].splitlines() if 'owner = "' in line)
            self.assertTrue(label.startswith("__COCOON_"))
            return {"action": "inspect", "items": [
                {"kind": "read", "path": "history.py", "start": 2},
                {"kind": "read", "path": "ownership.py", "match": label},
            ]}

        def edit_from_both_windows(packet):
            evidence = packet["observation"]
            for key in ("task", "verification", "contract_excerpt"):
                self.assertEqual(packet[key], original[0][key])
            self.assertIn(original[0]["observation"], evidence)
            self.assertIn("history.py: Lines 2-2 of 2.\n2: previous_limit = 1", evidence)
            self.assertIn("ownership.py: Lines 2-2 of 2.\n2: prior_owner", evidence)
            self.assertNotIn("history_header", evidence)
            self.assertNotIn("ownership_header", evidence)
            self.assertNotIn(address, evidence)
            return {"action": "change", "items": [
                {"path": "ledger.py", "start": 1, "end": 1, "new": "limit = 2"},
                {"path": "history.py", "start": 2, "end": 2, "new": "previous_limit = 2"},
            ]}

        original = []
        repeated = inspect("previous.py")
        frontier = ReadingFrontier([repeated, repeated, repeated, repeated, inspect("ledger.py", "policy.py"),
                                    request_missing, edit_from_both_windows, {"action": "finish"}])
        harness = Harness(Check(), frontier, NoChanges(), max_calls=8, vorace=True, profile="code",
                          worker_policy="none", cocoon="partial")
        report = harness.run(self.root, "Correct settlement according to RULES.md.", Verification(("check",)))

        self.assertEqual(report.status, "verified")
        self.assertEqual(report.changes, ["history.py", "ledger.py"])
        self.assertEqual([turn.get("focused_supplemental_reads") for turn in report.frontier_phases[-3:]],
                         [2, None, None])
        self.assertEqual(report.frontier_phases[-2]["change_batch"], {"requested": 2, "applied": 2, "rejected": 0})
        self.assertEqual(report.frontier_phases[-1]["request_phase"], "final_review")
        self.assertEqual([index for index, schema in enumerate(frontier.schemas) if schema is not None], [5, 6])
        self.assertEqual(frontier.schemas[6]["properties"]["action"]["enum"], ["change", "stop"])
        self.assertIn("inspect", frontier.schemas[5]["properties"]["action"]["enum"])

    def test_focused_supplement_does_not_accept_repeated_or_inexact_windows(self):
        (self.root / "file.py").write_text("first = 1\nsecond = 2\n")
        (self.root / "other.py").write_text("first = 1\n" + "abbreviated = " + "0" * 1250 + "\n")
        (self.root / "test_sensitive.py").write_text("first = 1\n")
        workspace = Workspace(self.root)
        checked = workspace.snapshot()
        known = (("read", "file.py: " + workspace.read("file.py", 1)),)
        valid = {"kind": "read", "path": "other.py", "start": 1}
        controls = (
            {"kind": "read", "path": "file.py", "start": 2},
            {"kind": "read", "path": "other.py", "start": 0},
            {"kind": "read", "path": "other.py", "start": True},
            {"kind": "read", "path": "other.py", "start": 2},
            {"kind": "read", "path": "other.py", "start": 3},
            {"kind": "read", "path": "other.py", "match": "missing symbol"},
            {"kind": "read", "path": "other.py", "start": 1, "match": "first"},
            {"kind": "read", "path": "test_sensitive.py", "start": 1},
            valid,
        )
        with patch.object(Workspace, "read", wraps=workspace.read) as read:
            self.assertEqual(len(supplement_focused_reads(workspace, (valid,), known, checked)), 1)
            read.assert_called_once()
        for item in controls:
            with self.subTest(item=item):
                self.assertEqual(supplement_focused_reads(workspace, (valid, item), known, checked), ())

    def test_explicit_entrypoint_finds_work_before_constructor_and_can_resume_late_focus(self):
        fixtures = {
            "jobs/__init__.py": "",
            "jobs/service.py": (
                "from .boot import begin\nfrom .options import options\nfrom .flow import execute\n\n"
                "class Dispatcher:\n"
                "    def __init__(self):\n        self.configuration = begin(options())\n\n"
                "    def run(self, record):\n        return execute(record)\n"
            ),
            "jobs/boot.py": "def begin(config):\n    return config\n",
            "jobs/options.py": "def options():\n    return {}\n",
            "jobs/flow.py": ("from .parser import decode\nfrom .limits import limit\n\n"
                             "def execute(record):\n    return limit(decode(record))\n"),
            "jobs/parser.py": "def decode(record):\n    return record\n",
            "jobs/limits.py": "def limit(value):\n    return 1\n",
            "RULES.md": "# Contract\n\nOn capacity_conflict, report the correct reserved limit.\n",
        }
        for index in range(10):
            fixtures[f"module_{index}.py"] = f"module_number = {index}\n"

        class Check:
            @staticmethod
            def run(root, *_args, **_kwargs):
                work = (root / "jobs/limits.py").read_text()
                if work == "def limit(value):\n    return 2\n":
                    return CommandResult(0, "Passed")
                return CommandResult(1, "AssertionError: capacity_conflict")

        def verify_entrypoint_packet(packet):
            evidence = packet["observation"]
            self.assertIn("jobs/service.py: Lines 9-10 of 10.", evidence)
            self.assertIn("jobs/flow.py: Lines 4-5 of 5.", evidence)
            self.assertIn("jobs/limits.py: Lines 1-2 of 2.", evidence)
            self.assertIn("jobs/parser.py: Lines 1-2 of 2.", evidence)
            self.assertNotIn("def __init__", evidence)
            self.assertNotIn("jobs/boot.py", evidence)
            self.assertNotIn("jobs/options.py", evidence)
            self.assertIn("capacity_conflict", packet["contract_excerpt"])

        def edit_from_evidence(packet):
            self.assertIn("jobs/limits.py: Lines 1-2 of 2.\n1: def limit(value):\n2:     return 1", packet["observation"])
            return {"action": "change", "items": [
                {"path": "jobs/limits.py", "start": 2, "end": 2, "new": "    return 2"},
            ]}

        repeated = inspect("jobs/service.py")
        for declines_early in (False, True):
            with self.subTest(declines_early=declines_early):
                for path, source in fixtures.items():
                    destination = self.root / path
                    destination.parent.mkdir(exist_ok=True)
                    destination.write_text(source)

                def early_reply(packet):
                    verify_entrypoint_packet(packet)
                    if declines_early:
                        return {"action": "stop", "summary": "The first repair needs broader context."}
                    return edit_from_evidence(packet)

                actions = [repeated, repeated, early_reply]
                if declines_early:
                    actions.extend([repeated, repeated, inspect("jobs/limits.py", "jobs/parser.py"), edit_from_evidence])
                frontier = ReadingFrontier([*actions, {"action": "finish"}])
                report = Harness(Check(), frontier, NoChanges(), max_calls=9, vorace=True, profile="code",
                                 worker_policy="none").run(self.root, "Read RULES.md and repair Dispatcher.run.",
                                                           Verification(("check",)))
                self.assertEqual(report.status, "verified")
                self.assertEqual(report.changes, ["jobs/limits.py"])
                self.assertEqual([i for i, t in enumerate(report.frontier_phases) if t.get("focused_entrypoint")], [2])
                if declines_early:
                    self.assertTrue(report.frontier_phases[2]["focused_entrypoint_fallback"])
                    self.assertTrue(report.frontier_phases[5]["focused_inspection"])

    def test_entrypoint_requires_complete_delivered_current_and_unambiguous_root(self):
        (self.root / "jobs").mkdir()
        (self.root / "jobs/__init__.py").write_text("")
        source = ("from .flow import execute\n\nclass Dispatcher:\n"
                  "    def run(self, record):\n        return execute(record)\n")
        (self.root / "jobs/service.py").write_text(source)
        (self.root / "jobs/flow.py").write_text("def execute(record):\n    return record\n")
        workspace = Workspace(self.root)
        checked = workspace.snapshot()
        path = "jobs/service.py"
        task = "Repair Dispatcher.run."
        full = ("read", f"{path}: {workspace.read(path, 1)}")
        partial = ("read", f"{path}: Lines 1-4 of 5. Next start: 5.\n" +
                   "\n".join(f"{i}: {line}" for i, line in enumerate(source.splitlines()[:4], 1)))
        self.assertEqual(len(focused_entrypoint_reads(workspace, task, {1: full}, {full}, checked)), 2)
        self.assertEqual(focused_entrypoint_reads(workspace, task, {1: full}, set(), checked), ())
        self.assertEqual(focused_entrypoint_reads(workspace, task, {1: partial}, {partial}, checked), ())
        self.assertEqual(focused_entrypoint_reads(workspace, "Repair run.", {1: full}, {full}, checked), ())

        (self.root / "jobs/another.py").write_text(source)
        other = ("read", f"jobs/another.py: {workspace.read('jobs/another.py', 1)}")
        self.assertEqual(focused_entrypoint_reads(workspace, task, {1: full, 2: other}, {full, other},
                                                  workspace.snapshot()), ())
        (self.root / "jobs/service.py").write_text(source.replace("execute(record)", "execute(str(record))"))
        self.assertEqual(focused_entrypoint_reads(workspace, task, {1: full}, {full}, checked), ())

    def test_large_code_workspace_refreshes_focused_reads_across_partial_repairs(self):
        fixtures = {
            "previous.py": "old_context_marker = True\n",
            "ledger.py": "name = 'ledger'\nfirst_guard = 1\nsecond_guard = 1\n",
            "policy.py": "expected_guards = 2\n",
            "rounding.py": "scale = 100\n",
        }
        for index in range(12):
            fixtures[f"module_{index}.py"] = f"module_number = {index}\n"

        first_assertion = "AssertionError: Expected a first_guard rejection"
        second_assertion = "AssertionError: Expected a second_guard rejection"

        class Check:
            def __init__(self, scenario):
                self.scenario = scenario
                self.diagnostics = []

            def run(self, root, *_args, **_kwargs):
                _, first, second = (root / "ledger.py").read_text().splitlines()
                if first != "first_guard = 2":
                    result = CommandResult(1, first_assertion)
                elif second != "second_guard = 2":
                    result = CommandResult(1, first_assertion if self.scenario in {"repeat", "still_red"}
                                           else second_assertion)
                elif self.scenario in {"cycle", "still_red"}:
                    result = CommandResult(1, first_assertion)
                else:
                    result = CommandResult(0, "Passed")
                self.diagnostics.append(result.output)
                return result

        repeated = inspect("previous.py")
        focused = inspect("ledger.py", "policy.py", "rounding.py")
        focused["items"][0]["start"] = 2
        first_edit = {"action": "change", "items": [
            {"path": "ledger.py", "start": 2, "end": 2, "new": "first_guard = 2"},
        ]}

        def finish_second_guard(packet, assertion=second_assertion):
            evidence = "\n".join([packet["observation"], *packet.get("repair_context", ())])
            self.assertIn(assertion, packet["verification"])
            self.assertIn("ledger.py: Lines 2-3 of 3.\n2: first_guard = 2\n3: second_guard = 1", evidence)
            self.assertIn("policy.py: Lines 1-1 of 1.\n1: expected_guards = 2", evidence)
            self.assertIn("rounding.py: Lines 1-1 of 1.\n1: scale = 100", evidence)
            self.assertNotIn("2: first_guard = 1", evidence)
            self.assertNotIn("old_context_marker", evidence)
            return {"action": "change", "items": [
                {"path": "ledger.py", "start": 3, "end": 3, "new": "second_guard = 2"},
            ]}

        def concurrent_edit(packet):
            proposed = finish_second_guard(packet)
            ledger = self.root / "ledger.py"
            ledger.write_text(ledger.read_text().replace("name = 'ledger'", "name = 'concurrent'"))
            return proposed

        for scenario in ("advance", "repeat", "still_red", "cycle", "late", "concurrent"):
            with self.subTest(scenario=scenario):
                for path, source in fixtures.items():
                    (self.root / path).write_text(source)
                late = scenario == "late"
                inspections = [inspect(f"module_{index}.py") for index in range(7)] if late else [repeated] * 4
                actions = [*inspections, focused, first_edit]
                same_assertion = scenario in {"repeat", "still_red"}
                if same_assertion:
                    actions.append(lambda packet: finish_second_guard(packet, first_assertion))
                else:
                    actions.append(concurrent_edit if scenario == "concurrent" else finish_second_guard)
                succeeds = scenario in {"advance", "repeat", "late"}
                actions.append({"action": "finish"} if succeeds else {"action": "stop"})
                frontier = ReadingFrontier(actions)
                check = Check(scenario)
                harness = Harness(check, frontier, NoChanges(), max_calls=12 if late else 9, vorace=True,
                                  profile="code", worker_policy="none")
                report = harness.run(self.root, "Correct both guard checks in the ledger.", Verification(("check",)))

                turns = report.frontier_phases
                focus = [index for index, turn in enumerate(turns) if turn.get("focused_inspection")]
                self.assertEqual(len(focus), 1)
                if late:
                    self.assertEqual(focus, [7])
                recovery = focus[0] + 1
                self.assertEqual(turns[recovery]["change_batch"]["applied"], 1)
                self.assertEqual(report.changes, ["ledger.py"])
                recoveries = [index for index, turn in enumerate(turns) if turn.get("focused_recovery_reads")]
                self.assertEqual(turns[recovery]["focused_continuation"], 3)
                self.assertEqual(turns[recovery]["focused_change_diagnostic"],
                                 "same_assertion" if same_assertion else "new_assertion")
                self.assertEqual(recoveries, [recovery, recovery + 1])
                second = turns[recovery + 1]
                self.assertEqual(second["focused_recovery_reads"], 3)
                self.assertNotIn("focused_continuation", second)
                if scenario == "concurrent":
                    self.assertEqual(second["change_batch"]["rejected"], 1)
                    self.assertIn("name = 'concurrent'", (self.root / "ledger.py").read_text())
                    self.assertIn("second_guard = 1", (self.root / "ledger.py").read_text())
                else:
                    self.assertEqual(second["change_batch"]["applied"], 1)
                if scenario == "still_red":
                    self.assertEqual(turns[recovery + 2]["request_phase"], "direct_recovery")
                    self.assertEqual(second["focused_change_diagnostic"], "same_assertion")
                if succeeds:
                    expected = [first_assertion, "Passed"] if same_assertion else [first_assertion, second_assertion, "Passed"]
                    self.assertEqual(list(dict.fromkeys(check.diagnostics)), expected)
                    self.assertEqual((report.status, report.verification["code"]), ("verified", 0))
                else:
                    self.assertEqual((report.status, report.verification["code"]), ("stopped", 1))

    def test_focused_import_reads_follow_visible_calls_instead_of_import_order(self):
        fixtures = {
            "pkg/__init__.py": "",
            "pkg/engine.py": "from .units import scale\nfrom .audit import log_event\n"
                             "from .history import seen_event as seen, remember\n\n"
                             "def outside(event):\n    scale(event)\n\n"
                             "def apply(event):\n    if seen(event):\n        remember(event)\n"
                             "    log_event(event)\n    return scale(event)\n",
            "pkg/audit.py": "def log_event(event):\n    return event\n",
            "pkg/history.py": "flag = True\n\ndef seen_event(event):\n    return bool(event)\n\n"
                              "def remember(event):\n    return event\n",
            "pkg/units.py": "def scale(event):\n    return event\n",
        }
        for path, contents in fixtures.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(contents)
        workspace = Workspace(self.root)
        checked = workspace.snapshot()
        path = "pkg/engine.py"
        source = f"{path}: {workspace.read(path, start=8, byte_limit=1200)}"

        related = focused_import_reads(workspace, (("read", source),), checked)

        self.assertEqual([item for item, _ in related], [
            {"kind": "read", "path": "pkg/history.py", "start": 3},
            {"kind": "read", "path": "pkg/audit.py", "start": 1},
        ])
        self.assertIn("pkg/history.py: Lines 3-7 of 7.\n3: def seen_event(event):", related[0][1])
        self.assertIn("6: def remember(event):", related[0][1])
        self.assertIn("pkg/audit.py: Lines 1-2 of 2.\n1: def log_event(event):", related[1][1])
        self.assertTrue(all(len(result.encode()) <= 700 for _, result in related))

    def test_focused_import_reads_ignore_ambiguous_sensitive_stale_and_truncated_sources(self):
        fixtures = {
            "pkg/__init__.py": "",
            "pkg/engine.py": "from .stale import changed\nfrom .secret_notes import hidden\n"
                             "from .test_snapshot import protected\nfrom .ambiguous import choice\n"
                             "from .wide import large\nfrom .already import existing\n"
                             "from .valid import useful, shadowed\n\n"
                             "def apply(shadowed):\n    changed()\n    hidden()\n    protected()\n    choice()\n"
                             "    large()\n    existing()\n    shadowed()\n    return useful()\n",
            "pkg/stale.py": "def changed():\n    return 1\n",
            "pkg/secret_notes.py": "def hidden():\n    return 2\n",
            "pkg/test_snapshot.py": "def protected():\n    return 3\n",
            "pkg/ambiguous.py": "def choice():\n    return 4\n",
            "pkg/ambiguous/__init__.py": "def choice():\n    return 5\n",
            "pkg/wide.py": "def large():\n    return " + repr("x" * 1000) + "\n",
            "pkg/already.py": "def existing():\n    return 6\n",
            "pkg/valid.py": "def shadowed():\n    return 7\n\ndef useful():\n    return 8\n",
        }
        for path, contents in fixtures.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(contents)
        workspace = Workspace(self.root)
        checked = workspace.snapshot()
        engine = "pkg/engine.py"
        existing = "pkg/already.py"
        requested = tuple(("read", f"{path}: {workspace.read(path, byte_limit=1200)}")
                          for path in (engine, existing))
        (self.root / "pkg/stale.py").write_text("def changed():\n    return 9\n")

        related = focused_import_reads(workspace, requested, checked)

        self.assertEqual([item for item, _ in related], [{"kind": "read", "path": "pkg/valid.py", "start": 4}])
        self.assertIn("4: def useful():\n5:     return 8", related[0][1])
        (self.root / engine).write_text(fixtures[engine].replace("return useful()", "return 0"))
        self.assertEqual(focused_import_reads(workspace, requested, checked), ())
