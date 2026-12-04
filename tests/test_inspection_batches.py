import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mygalia.harness import Harness, Verification
from mygalia.models import Usage
from mygalia.sandbox import CommandResult
from mygalia.workers import WorkerReport
from mygalia.workspace import Workspace


class InspectBatchTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.files = ["one.txt", "two.txt", "three.txt", "four.txt", "five.txt"]
        for path in self.files:
            (self.root / path).write_text(f"evidence from {path}\n")
        self.reads = []
        original_read = Workspace.read

        def capture_read(workspace, path, *args, **kwargs):
            self.reads.append(path)
            return original_read(workspace, path, *args, **kwargs)

        patcher = patch.object(Workspace, "read", capture_read)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_harness(self, actions, *, mode="gamma", locally_green=False, max_calls=7, cocoon="false"):
        (self.root / "app.py").write_text("ready = False\n")

        class Worker:
            def run(self, worker, root, *_args, **_kwargs):
                if worker == "tarantula" and locally_green:
                    (root / "app.py").write_text("ready = True\n")
                return WorkerReport(worker, 0, {"files": ["app.py"]}, Usage())

        class Check:
            def run(self, root, *_args, **_kwargs):
                green = (root / "app.py").read_text() == "ready = True\n"
                return CommandResult(int(not green), "independent check")

        class Frontier:
            input_bytes = 4000

            def __init__(self):
                self.usage = Usage()
                self.prompts = []

            def call(self, _system, prompt, **_kwargs):
                self.prompts.append(json.loads(prompt))
                self.usage.calls += 1
                return json.dumps(next(actions))

        actions = iter(actions)
        frontier = Frontier()
        report = Harness(Check(), frontier, Worker(), max_calls=max_calls, cocoon=cocoon).run(
            self.root, "Inspect evidence as needed and update the status.", Verification(("verify",)), mode=mode,
        )
        return report, frontier.prompts

    @staticmethod
    def request(*paths):
        return {"action": "inspect", "items": [{"kind": "read", "path": path} for path in paths]}

    def test_work_batches_process_only_three_and_report_the_rest_in_both_arms(self):
        for mode in ("gamma", "frontier"):
            with self.subTest(mode=mode):
                self.reads.clear()
                report, prompts = self.run_harness([self.request(*self.files), {"action": "stop"}], mode=mode)
                self.assertEqual(self.reads, self.files[:3])
                self.assertEqual(report.frontier_phases[0]["inspection_batch"],
                                 {"requested": 5, "processed": 3, "deferred": 2, "rejected": False})
                self.assertEqual(prompts[1]["inspection_deferred"], 2)
                self.assertNotIn("inspection_batch", report.frontier_phases[1])
                self.assertIn("evidence from three.txt", prompts[1]["observation"])
                self.assertNotIn("evidence from four.txt", prompts[1]["observation"])
                self.assertEqual(report.status, "stopped")

    def test_review_normalizes_before_deduplication_in_both_arms(self):
        change = {"action": "change", "items": [{"path": "app.py", "old": "ready = False", "new": "ready = True"}]}
        for mode in ("gamma", "frontier"):
            with self.subTest(mode=mode):
                self.reads.clear()
                setup = [] if mode == "gamma" else [change]
                first = self.request(*self.files[:4])
                repeated = self.request(*self.files[:3], self.files[-1])
                report, prompts = self.run_harness([*setup, first, repeated, self.request(self.files[3]),
                                                     {"action": "finish"}], mode=mode, locally_green=True)
                self.assertEqual(report.status, "verified")
                self.assertEqual(self.reads, self.files[:4])
                turns = report.frontier_phases[len(setup):]
                self.assertEqual([turn["phase"] for turn in turns], ["review"] * 4)
                self.assertEqual(turns[0]["inspection_batch"],
                                 {"requested": 4, "processed": 3, "deferred": 1, "rejected": False})
                self.assertEqual(turns[1]["inspection_batch"],
                                 {"requested": 4, "processed": 0, "deferred": 1, "rejected": False})
                self.assertIn("already ran", prompts[len(setup) + 2]["feedback"])
                self.assertEqual(prompts[len(setup) + 2]["inspection_deferred"], 1)
                self.assertNotIn("inspection_deferred", prompts[-1])

    def test_empty_and_unavailable_batches_remain_invalid(self):
        report, prompts = self.run_harness([{"action": "inspect", "items": []}, {"action": "stop"}], mode="frontier")
        self.assertEqual(self.reads, [])
        self.assertEqual(report.events, ["invalid_response", "stop"])
        self.assertEqual(report.frontier_phases[0]["inspection_batch"],
                         {"requested": 0, "processed": 0, "deferred": 0, "rejected": True})
        self.assertNotIn("inspection_deferred", prompts[1])
        report, _ = self.run_harness([self.request(*self.files)], locally_green=True, max_calls=1)
        self.assertEqual(self.reads, [])
        self.assertEqual(report.events, ["invalid_response"])
        self.assertEqual(report.frontier_phases[0]["inspection_batch"],
                         {"requested": 5, "processed": 0, "deferred": 0, "rejected": True})

    def test_oversized_changes_do_not_apply_any_edit(self):
        edits = [{"path": path, "old": "evidence", "new": "overwritten"} for path in self.files[:4]]
        report, prompts = self.run_harness([{"action": "change", "items": edits}, {"action": "stop"}],
                                           mode="frontier")
        self.assertEqual(report.changes, [])
        for path in self.files:
            self.assertEqual((self.root / path).read_text(), f"evidence from {path}\n")
        self.assertIn("Supply one to three action items", prompts[1]["feedback"])
        self.assertNotIn("inspection_batch", report.frontier_phases[0])

    def test_inspection_is_read_only_and_defers_items_before_cocoon_restoration(self):
        nested_tail = []
        for _ in range(60):
            nested_tail = [nested_tail]
        invalid = {"kind": "change", "path": self.files[0], "old": "evidence", "new": "overwrite"}
        action = self.request(*self.files[1:3])
        action["items"] = [invalid, *action["items"], nested_tail]
        report, prompts = self.run_harness([action, {"action": "stop"}], mode="frontier", cocoon="partial")
        self.assertEqual(self.reads, self.files[1:3])
        self.assertEqual(report.changes, [])
        self.assertEqual((self.root / self.files[0]).read_text(), f"evidence from {self.files[0]}\n")
        self.assertIn("Unknown inspection kind", prompts[1]["observation"])
        self.assertEqual(report.frontier_phases[0]["inspection_batch"],
                         {"requested": 4, "processed": 3, "deferred": 1, "rejected": False})
