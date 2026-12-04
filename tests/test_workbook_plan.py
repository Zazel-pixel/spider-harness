import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from mygalia import workbook_plan
from mygalia.harness import Harness, Verification
from mygalia.models import Usage
from mygalia.sandbox import CommandResult
from mygalia.worker_entry import run as run_worker
from mygalia.workers import WorkerReport, Workers
from mygalia.xlsx import read_sheet
import test_xlsx


_REPLY = {
    "groups": [{"sheet": "Plan & marge", "start": "C3", "rows": [[{"formula": "A3+Archives!F4"}]]}],
    "companion": {"items": 11},
}


class WorkbookPlanTests(unittest.TestCase):
    def setUp(self):
        fixture = test_xlsx.SpreadsheetTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.root, self.workspace, self.book = fixture.root, fixture.workspace, fixture.book
        self.companion = self.root / "companion.json"
        self.companion.write_text("{}\n")
        self.book.chmod(0o640)
        self.companion.chmod(0o660)
        (self.root / "policy.md").write_text("The companion count must match the worksheet calculation.\n")
        self.scope = workbook_plan.parse_workbook_plan_scope(json.dumps({
            "workbook": "plan.xlsx", "companion": "companion.json", "inputs": ["policy.md"],
            "windows": [{"sheet": "Plan & marge", "start": 3, "end": 3},
                        {"sheet": "Archives", "start": 4, "end": 4}],
        }))
        self.task = "Update plan.xlsx and companion.json from policy.md and both reference rows."
        self.original = self.state()

    def state(self):
        return tuple((path.read_bytes(), path.stat().st_mode) for path in (self.book, self.companion))

    def verify(self):
        view = read_sheet(self.workspace, "plan.xlsx", sheet="Plan & marge", cell="C3")
        valid = 'formula "A3+Archives!F4"; cached 11' in view and json.loads(self.companion.read_text()) == {"items": 11}
        return {"code": 0 if valid else 1, "output": "The worksheet and companion counts must reconcile."}

    def prepared(self):
        return workbook_plan.prepare_workbook_plan(self.workspace, self.scope, self.task)

    def response(self, reply):
        return {"message": {"content": json.dumps(reply)}}

    def test_explicit_workbook_plan_closes_before_any_supervision(self):
        def verify(root, *args, **kwargs):
            self.assertEqual(root, self.root)
            outcome = self.verify()
            return CommandResult(outcome["code"], outcome["output"])

        chat = Mock(return_value=self.response(_REPLY))
        sandbox = SimpleNamespace(run=verify)

        def local_worker(kind, root, instruction, **options):
            if kind == "spider":
                return WorkerReport(kind, 0, {"files": ["policy.md"]}, Usage())
            self.assertTrue(options["workbook_tools"])
            self.assertTrue(options["stop_on_pass"])
            self.assertIsNotNone(options["masker"])
            files, reason = workbook_plan.attempt_workbook_plan(
                root, options["workbook_plan"], chat=chat, verify=lambda: {
                    "code": options["verify"]().code, "output": "independent fixture check",
                },
            )
            self.assertEqual(reason, "")
            return WorkerReport(kind, 0, {"files": files, "workbook_plan": "verified"}, Usage(calls=1))

        def review(system, prompt, *, phase, **kwargs):
            self.assertEqual(phase, "xlsx_review")
            self.assertNotEqual(self.state(), self.original)
            frontier.usage.calls += 1
            return '{"action":"finish"}'

        frontier = SimpleNamespace(input_bytes=8000, usage=Usage(), call=review)
        result = Harness(sandbox, frontier, SimpleNamespace(run=local_worker), max_calls=3, vorace=True,
                         profile="enterprise", cocoon="full", workbook_plan=self.scope).run(
                             self.root, self.task, Verification(("verify",)),
                         )
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.workers[-1]["workbook_plan"], "verified")
        self.assertEqual(result.frontier["calls"], 1)
        self.assertEqual(result.frontier_phases[0]["check"], "PASS")
        chat.assert_called_once()
        prompt = chat.call_args.args[0]["messages"][1]["content"]
        self.assertIn("A3=7", prompt)
        self.assertIn("F4=formula", prompt)
        self.assertIn((self.root / "policy.md").read_text(), prompt)

    def test_rejected_companion_and_second_write_restore_bytes_and_modes(self):
        prepared = self.prepared()
        bad = {**_REPLY, "companion": {"items": 12}}

        def verify_dirty():
            state = self.state()
            self.assertNotEqual(state[0], self.original[0])
            self.assertNotEqual(state[1], self.original[1])
            return self.verify()

        files, reason = workbook_plan.attempt_workbook_plan(
            self.root, prepared, chat=Mock(return_value=self.response(bad)), verify=verify_dirty,
        )
        self.assertEqual(files, [])
        self.assertIn("reconcile", reason)
        self.assertEqual(self.state(), self.original)

        real_writer = workbook_plan._write

        for after_replace in (False, True):
            with self.subTest(after_replace=after_replace):
                fail_once = True

                def fail_companion(path, image):
                    nonlocal fail_once
                    if path == self.companion and fail_once:
                        fail_once = False
                        if after_replace:
                            real_writer(path, image)
                        raise OSError("fixture second write failed")
                    return real_writer(path, image)

                with patch.object(workbook_plan, "_write", side_effect=fail_companion):
                    files, reason = workbook_plan.attempt_workbook_plan(
                        self.root, prepared, chat=Mock(return_value=self.response(_REPLY)), verify=Mock(),
                    )
                self.assertEqual(files, [])
                self.assertIn("second write", reason)
                self.assertEqual(self.state(), self.original)

    def test_requires_existing_explicit_evidence_and_rejects_stale_plan(self):
        with self.assertRaises(FileNotFoundError):
            workbook_plan.prepare_workbook_plan(self.workspace, {**self.scope, "inputs": ["missing.md"]}, self.task)
        with self.assertRaisesRegex(ValueError, "Unknown worksheet"):
            workbook_plan.prepare_workbook_plan(self.workspace, {
                **self.scope, "windows": [{"sheet": "Missing", "start": 1, "end": 1}],
            }, self.task)
        prepared = self.prepared()
        (self.root / "policy.md").write_text("Changed while the local proposal was produced.\n")
        verify = Mock()
        files, reason = workbook_plan.attempt_workbook_plan(
            self.root, prepared, chat=Mock(return_value=self.response(_REPLY)), verify=verify,
        )
        self.assertEqual(files, [])
        self.assertIn("inputs changed", reason)
        verify.assert_not_called()
        self.assertEqual(self.state(), self.original)

    def test_workbook_plan_shares_worker_model_time_and_call_cap(self):
        sandbox = Mock()
        sandbox.run.return_value = CommandResult(0, 'GAMMA_WORKER_RESULT:{"files":[]}')
        workers = Workers(sandbox, self.root, self.root, model="base", repair_model="other", steps=8, timeout=160)
        masker, verify = Mock(), Mock()
        with patch("mygalia.workers.OllamaBridge") as bridge_type, patch("mygalia.workers.threading.Thread"):
            bridge_type.return_value.__enter__.return_value.usage = Usage()
            workers.run("tarantula", self.root, self.task, verify=verify, stop_on_pass=True,
                        masker=masker, workbook_tools=True, workbook_plan=self.prepared())
        settings = bridge_type.call_args.kwargs
        request = json.loads(sandbox.run.call_args.kwargs["input_text"])
        self.assertEqual(settings["model"], "base")
        self.assertEqual(settings["calls"], request["steps"])
        self.assertEqual(settings["workbook_plan_timeout"], 40)
        self.assertEqual(sandbox.run.call_args.kwargs["timeout"], 160)
        self.assertIs(settings["masker"], masker)

    def test_worker_entry_charges_one_slot_and_passes_rejection_to_native(self):
        settings = SimpleNamespace(
            budgets=SimpleNamespace(context_pack_tokens=900, history_tool_tokens=2600, tool_output_tokens=900),
            providers={"ollama": SimpleNamespace()}, web=SimpleNamespace(), exec_policy=SimpleNamespace(),
            scaffold=SimpleNamespace(), prey=SimpleNamespace(), verify=SimpleNamespace(),
        )
        agent = Mock()
        agent.run_turn.return_value = SimpleNamespace(reply="native work", files_touched=[])
        modules = {
            "spider_harness": SimpleNamespace(llm=SimpleNamespace(OllamaProvider=Mock())),
            "spider_harness.config": SimpleNamespace(
                SpiderPaths=SimpleNamespace, default_config=Mock(return_value=settings), ensure_spider_dirs=Mock(),
            ),
            "spider_harness.db": SimpleNamespace(SpiderDB=MagicMock()),
            "spider_harness.graph": SimpleNamespace(ContextPacker=Mock()),
            "spider_harness.indexer": SimpleNamespace(SpiderIndexer=Mock()),
            "spider_harness.agent": SimpleNamespace(SpiderAgent=Mock(return_value=agent)),
        }
        request = {"worker": "tarantula", "model": "base", "automatic_check": True, "steps": 8, "call_timeout": 100,
                   "task": self.task, "workbook_plan_timeout": 40, "workbook_plan": self.prepared()}
        with (patch.dict(sys.modules, modules), patch.object(sys, "path", sys.path.copy()),
              patch.object(workbook_plan, "attempt_workbook_plan", return_value=([], "fixture oracle denied")) as plan):
            result = run_worker(request)
        plan.assert_called_once()
        self.assertEqual(result["workbook_plan"], "rejected")
        self.assertEqual(agent.run_turn.call_args.kwargs["max_steps"], 7)
        self.assertIn("fixture oracle denied", agent.run_turn.call_args.args[0])
