from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from mygalia.harness import RunReport, Verification
from mygalia.models import Usage
from mygalia.pi import PiRunner
from mygalia.sandbox import CommandResult
from mygalia.workers import WorkerReport


class PiWorkerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "app.py").write_text("VERSION = 1\n")
        self.runner = object.__new__(PiRunner)
        self.runner.sandbox = Mock()
        self.runner.run = Mock()
        self.verifier = Verification(("verify",), timeout=90)
        self.local_usage = Usage(calls=2, input=89, output=11)
        self.worker_report = WorkerReport("tarantula", 2.5, {
            "reply": "raw worker reply", "files": ["invented.py"], "checks": 1, "model": "qwen3:8b",
        }, self.local_usage, error="raw worker error")
        self.workers = Mock()
        self.workers.run.return_value = self.worker_report
        self.remote_usage = Usage(calls=3, input=700, output=70).report()
        self.native = RunReport("pi", "stopped", "Native agent stopped.", 4, [], {"code": 0},
                                self.remote_usage, [], native_termination={"limit_reason": "calls"})
        self.runner.run.return_value = self.native

    def test_native_receives_current_verification_and_only_observed_paths(self):
        self.runner.sandbox.run.side_effect = [CommandResult(0, "local callback passed"),
                                               CommandResult(0, f"{self.root}/app.py checked\n" + "é" * 800)]

        def local(worker, root, task, *, verify, stop_on_pass):
            self.assertEqual((worker, root, stop_on_pass), ("tarantula", self.root, True))
            self.assertIn("Original request\n", task)
            self.assertIn("first check failed", task)
            (root / "app.py").write_text("VERSION = 2\n")
            self.assertEqual(verify().code, 0)
            return self.worker_report

        def native(root, task, verifier, current):
            self.assertEqual((root, verifier), (self.root, self.verifier))
            self.assertEqual((root / "app.py").read_text(), "VERSION = 2\n")
            self.assertTrue(task.startswith("Original request\n"))
            self.assertIn('["app.py"]', task)
            self.assertNotIn("invented.py", task)
            self.assertNotIn("raw worker", task + current.output)
            self.assertEqual(current.code, 0)
            self.assertTrue(current.output.startswith("app.py checked\n"))
            self.assertLessEqual(len(current.output.encode()), 1100)
            (root / "native.py").write_text("DONE = True\n")
            return self.native

        self.workers.run.side_effect = local
        self.runner.run.side_effect = native
        with patch("mygalia.pi.monotonic", side_effect=[10, 20]):
            report = self.runner.run_with_worker(self.root, "Original request", self.verifier,
                                                 CommandResult(1, "first check failed"), self.workers)

        self.workers.run.assert_called_once()
        self.runner.run.assert_called_once()
        self.assertEqual([call.kwargs["timeout"] for call in self.runner.sandbox.run.call_args_list], [30, 90])
        self.assertEqual((report.mode, report.status, report.seconds), ("pi_worker", "stopped", 10))
        self.assertEqual(report.changes, ["app.py", "native.py"])
        self.assertEqual(report.frontier, self.remote_usage)
        self.assertEqual(report.native_termination, self.native.native_termination)
        self.assertEqual(report.workers, [{"worker": "tarantula", "seconds": 2.5, "files": ["app.py"],
                                           "model": "qwen3:8b", "checks": 1,
                                           "usage": self.local_usage.report()}])

    def test_native_receives_no_worker_handoff_without_observed_changes(self):
        current = CommandResult(1, "current check")
        self.runner.sandbox.run.return_value = current
        report = self.runner.run_with_worker(self.root, "Original request", self.verifier,
                                             CommandResult(1, "first check"), self.workers)

        self.runner.run.assert_called_once_with(self.root, "Original request", self.verifier, current)
        self.assertEqual(report.workers[0]["files"], [])
        self.assertEqual(report.workers[0]["usage"], self.local_usage.report())

    def test_native_never_runs_after_worker_changes_existing_protected_test(self):
        path = self.root / "tests" / "test_app.py"
        path.parent.mkdir()
        path.write_text("assert True\n")

        def local(*args, **kwargs):
            path.write_text("assert False\n")
            return self.worker_report

        self.workers.run.side_effect = local
        report = self.runner.run_with_worker(self.root, "Original request", self.verifier,
                                             CommandResult(1, "first check"), self.workers)

        self.runner.run.assert_not_called()
        self.runner.sandbox.run.assert_not_called()
        self.assertEqual((report.mode, report.status), ("pi_worker", "stopped"))
        self.assertEqual(report.changes, ["tests/test_app.py"])
        self.assertEqual(report.verification["code"], 125)
        self.assertEqual(report.frontier, Usage().report())
        self.assertEqual(report.workers[0]["usage"], self.local_usage.report())

    def test_worker_skipped_when_initial_check_did_not_report_a_task_failure(self):
        initial = CommandResult(125, "sandbox failure")
        report = self.runner.run_with_worker(self.root, "Original request", self.verifier, initial, self.workers)

        self.workers.run.assert_not_called()
        self.runner.run.assert_called_once_with(self.root, "Original request", self.verifier, initial)
        self.assertEqual((report.mode, report.workers), ("pi_worker", []))
