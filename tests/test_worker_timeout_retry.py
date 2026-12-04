import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

from mygalia.cocoon import CocoonRedactor
from mygalia.harness import Harness, Verification
from mygalia.modes import STYLE_HEADER
from mygalia.models import ModelError, Usage
from mygalia.sandbox import CommandResult, Sandbox
from mygalia.worker_entry import native_execution_counts
from mygalia.workers import OllamaBridge, WorkerReport, Workers


class WorkerTimeoutRetryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_style_receipt_requires_complete_user_guidance_on_the_masked_wire_and_a_measured_reply(self):
        style = "Read the public check first.\nTrace the failing condition."
        note = f"Repair for team@example.org.\n\n{STYLE_HEADER}\n{style}"
        reply = {"prompt_eval_count": 58, "eval_count": 10, "message": {"content": "An edit."}}
        cases = (
            ("user", style, note, {}, True),
            ("assistant", style, note, {}, False),
            ("user", style, note.removesuffix(" condition."), {}, False),
            ("user", style, note + " and continue", {}, False),
            ("user", style, note, {"done_reason": "length"}, False),
            ("user", style, note, {"eval_count": 0}, False),
            ("user", "Read team@example.org.", f"{STYLE_HEADER}\nRead team@example.org.", {}, False),
        )
        for role, expected_style, content, override, expected in cases:
            with self.subTest(role=role, override=override, expected=expected):
                with patch("socketserver.UnixStreamServer.__init__", return_value=None):
                    bridge = OllamaBridge(self.root / "ollama.sock", model="fixture", calls=1, context=8192,
                                          output=1200, timeout=1, masker=CocoonRedactor(),
                                          expected_style=expected_style)
                with patch("mygalia.workers.http_json", return_value=reply | override) as request:
                    bridge.dispatch({"messages": [{"role": role, "content": content}]})
                self.assertEqual(bridge.style_reply_observed, expected)
                self.assertNotIn("team@example.org", json.dumps(request.call_args.args[1]))

    def test_sandbox_distinguishes_real_timeout_from_process_exit_124(self):
        sandbox = object.__new__(Sandbox)

        def process_exit(*_args, stdout, **_kwargs):
            stdout.write(b"Command timed out\n")
            return SimpleNamespace(returncode=124)

        with patch.object(sandbox, "command", return_value=["fixture"]):
            with patch("mygalia.sandbox.subprocess.run", side_effect=process_exit):
                process = sandbox.run(self.root, ["fixture"])
            with patch("mygalia.sandbox.subprocess.run", side_effect=subprocess.TimeoutExpired("fixture", 30)):
                timeout = sandbox.run(self.root, ["fixture"])
        self.assertEqual(process.code, 124)
        self.assertEqual(timeout.code, 124)
        self.assertFalse(process.timed_out)
        self.assertTrue(timeout.timed_out)

    def test_worker_report_exposes_authoritative_exit_details_on_both_paths(self):
        sandbox = Mock()
        workers = Workers(sandbox, self.root, self.root, model="model", steps=12, timeout=30)
        with patch("mygalia.workers.OllamaBridge") as bridge_type, patch("mygalia.workers.threading.Thread"):
            bridge = bridge_type.return_value.__enter__.return_value
            bridge.usage = Usage()
            bridge.check_calls = 3
            sandbox.run.return_value = CommandResult(
                0, 'GAMMA_WORKER_RESULT:{"reply":"ready","exit_code":124,"timed_out":true,"checks":0,'
                   '"style_reply_observed":true}',
            )
            bridge.style_reply_observed = False
            marked = workers.run("tarantula", self.root, "Inspect", expected_style="Read the public check first.")
            sandbox.run.return_value = CommandResult(124, "Command timed out\n", timed_out=True)
            timeout = workers.run("tarantula", self.root, "Inspect")
        for report, expected in ((marked, (0, False, 3)), (timeout, (124, True, 3))):
            self.assertEqual(tuple(report.data[key] for key in ("exit_code", "timed_out", "checks")), expected)
        self.assertEqual(marked.data["reply"], "ready")
        self.assertFalse(marked.style_reply_observed)
        self.assertIn("timed out", timeout.error)

    def test_ollama_timeout_is_derived_from_transport_error(self):
        timeout = ModelError("Local request failed")
        timeout.__cause__ = URLError(TimeoutError())
        retry = {"prompt_eval_count": 1, "eval_count": 2}
        with patch("socketserver.UnixStreamServer.__init__", return_value=None):
            bridge = OllamaBridge(self.root / "ollama.sock", model="base", calls=2, context=8192,
                                  output=650, timeout=30)
        with patch("mygalia.workers.http_json", side_effect=[timeout, retry]):
            with self.assertRaises(ModelError):
                bridge.dispatch({"messages": []})
            self.assertTrue(bridge.provider_timed_out)
            self.assertEqual(bridge.usage.uncertain, 1)
            self.assertEqual(bridge.dispatch({"messages": []}), retry)
            self.assertFalse(bridge.provider_timed_out)

    def run_harness(self, telemetry, *, first_changed=False, delegate=False, retry=True,
                    first_calls=0, uncertain=0, error="Command timed out"):
        (self.root / "app.py").write_text("value = 1\n")

        class FixtureWorkers:
            repair_model = "same"

            def __init__(self):
                self.tarantula_calls = []

            def run(self, worker, root, instruction, *, repair=False, **_kwargs):
                if worker == "spider":
                    return WorkerReport(worker, 0, {"files": ["app.py"]}, Usage())
                self.tarantula_calls.append((repair, instruction))
                if repair:
                    (root / "app.py").write_text("value = 2\n")
                    return WorkerReport(worker, 0, {"exit_code": 0}, Usage())
                if first_changed:
                    (root / "app.py").write_text("value = 3\n")
                return WorkerReport(worker, 0, telemetry, Usage(calls=first_calls, uncertain=uncertain), error=error)

        class Check:
            def run(self, root, *_args, **_kwargs):
                green = (root / "app.py").read_text() == "value = 2\n"
                return CommandResult(int(not green), "independent check")

        class Frontier:
            input_bytes = 4000

            def __init__(self):
                self.usage = Usage()

            def call(self, _system, _prompt, *, phase, **_kwargs):
                self.usage.calls += 1
                if phase == "work" and delegate:
                    return json.dumps({"action": "delegate", "instruction": "Set the verified value."})
                return json.dumps({"action": "finish" if phase == "review" else "stop"})

        workers = FixtureWorkers()
        report = Harness(Check(), Frontier(), workers, max_calls=4).run(
            self.root, "Set the value to two.", Verification(("verify",)),
        )
        self.assertEqual([repair for repair, _ in workers.tarantula_calls], [False, True] if retry else [False])
        return report, workers.tarantula_calls

    def test_empty_timeout_only_skips_automatic_identical_repair(self):
        telemetry = {"exit_code": 124, "timed_out": True, "checks": 0, "model": "same"}
        report, _ = self.run_harness(telemetry, retry=False)
        self.assertIn("automatic_repair_skipped_timeout", report.events)
        self.assertEqual(report.workers[1]["exit_code"], 124)
        self.assertTrue(report.workers[1]["timed_out"])
        self.assertEqual(report.status, "stopped")
        report, calls = self.run_harness(telemetry, delegate=True)
        self.assertIn("automatic_repair_skipped_timeout", report.events)
        self.assertIn("delegate", report.events)
        self.assertIn("Supervisor repair direction", calls[1][1])
        self.assertEqual(report.status, "verified")

    def test_repair_is_preserved_if_there_is_progress_a_different_model_or_missing_evidence(self):
        telemetry = {"exit_code": 124, "timed_out": True, "checks": 0, "model": "same"}
        for changes in ({"checks": 3}, {"checks": 10}, {"checks": None}, {"checks": False}, {"model": "other"},
                        {"model": None}, {"exit_code": None}, {"exit_code": 1}, {"timed_out": False},
                        {"timed_out": None}):
            with self.subTest(changes=changes):
                report, calls = self.run_harness(telemetry | changes)
                self.assertNotIn("automatic_repair_skipped_timeout", report.events)
                self.assertIn("remaining requirement", calls[1][1])
                self.assertEqual(report.status, "verified")
        report, _ = self.run_harness(telemetry, first_changed=True)
        self.assertNotIn("automatic_repair_skipped_timeout", report.events)
        self.assertEqual(report.status, "verified")

    def test_native_step_limit_only_skips_automatic_identical_repair(self):
        telemetry = {"exit_code": 0, "timed_out": False, "checks": 0, "model": "same", "step_limit": 20}
        report, calls = self.run_harness(telemetry, first_calls=20, error="", retry=False)
        self.assertIn("automatic_repair_skipped_step_limit", report.events)
        self.assertEqual(len(calls), 1)
        self.assertEqual((report.status, report.verification["code"]), ("stopped", 1))

        report, calls = self.run_harness(telemetry, first_calls=20, error="", delegate=True)
        self.assertIn("automatic_repair_skipped_step_limit", report.events)
        self.assertIn("Supervisor repair direction", calls[1][1])
        self.assertEqual((report.status, report.verification["code"]), ("verified", 0))

    def test_step_limit_requires_authoritative_no_progress_result(self):
        telemetry = {"exit_code": 0, "timed_out": False, "checks": 0, "model": "same", "step_limit": 20}
        for override in (
            {"model": "other"}, {"checks": 1}, {"checks": False},
            {"step_limit": None}, {"step_limit": True}, {"step_limit": 0}, {"step_limit": 21},
            {"exit_code": 1}, {"timed_out": None},
        ):
            with self.subTest(override=override):
                report, _ = self.run_harness(telemetry | override, first_calls=20, error="")
                self.assertNotIn("automatic_repair_skipped_step_limit", report.events)
                self.assertEqual(report.status, "verified")
        for options in ({"first_calls": 19}, {"first_changed": True}, {"uncertain": 1}, {"error": "Missing report"}):
            with self.subTest(options=options):
                report, _ = self.run_harness(telemetry, **({"first_calls": 20, "error": ""} | options))
                self.assertNotIn("automatic_repair_skipped_step_limit", report.events)
                self.assertEqual(report.status, "verified")

    def test_ollama_timeout_skips_only_automatic_retry_with_same_model_and_no_progress(self):
        telemetry = {"exit_code": 1, "timed_out": False, "provider_timed_out": True,
                     "checks": 0, "model": "same"}
        report, _ = self.run_harness(telemetry, retry=False)
        self.assertIn("automatic_repair_skipped_timeout", report.events)
        self.assertFalse(report.workers[1]["timed_out"])
        self.assertTrue(report.workers[1]["provider_timed_out"])
        report, _ = self.run_harness(telemetry | {"model": "other"})
        self.assertNotIn("automatic_repair_skipped_timeout", report.events)
        report, _ = self.run_harness(telemetry, first_changed=True)
        self.assertNotIn("automatic_repair_skipped_timeout", report.events)

    def test_native_telemetry_only_exposes_aggregate_counts(self):
        private_call_fields = {"tool_name": "unexpected-private-tool", "args_hash": "private-token",
                               "path": "private-path", "output": "private-body"}
        outcome = SimpleNamespace(
            tool_executions=[
                SimpleNamespace(launched=True, status="succeeded", **private_call_fields),
                SimpleNamespace(launched=True, status="failed", **private_call_fields),
                SimpleNamespace(launched=False, status="duplicate_blocked", **private_call_fields),
            ],
            rewinds=1,
        )
        counts = native_execution_counts(outcome)
        self.assertEqual(counts, {"native_tool_launches": 2, "native_tool_failures": 1,
                                  "native_tool_duplicates": 1, "native_rewinds": 1})
        report, _ = self.run_harness({
            **counts, "native_rewinds": "private-content", "native_tool_failures": True,
            "native_arguments": "private-content",
        })
        stats = {key: value for key, value in report.workers[1].items() if key.startswith("native_")}
        self.assertEqual(stats, {"native_tool_launches": 2, "native_tool_duplicates": 1})
