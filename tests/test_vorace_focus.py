import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from mygalia.harness import Harness, Verification, initial_repair_scope, source_preview
from mygalia.models import Usage
from mygalia.routing import RouteDecision
from mygalia.sandbox import CommandResult
from mygalia.worker_entry import run as run_worker
from mygalia.workers import WorkerReport, Workers
from mygalia.workspace import Workspace


class FixtureFrontier:
    input_bytes = 8000

    def __init__(self):
        self.usage = Usage()

    def call(self, system, prompt, *, phase, **limits):
        assert phase == "review"
        self.usage.calls += 1
        return '{"action":"finish"}'


class FixtureWorkers:
    model = "base"
    repair_model = "strong"
    timeout = 300
    steps = 20

    def __init__(self):
        self.calls = []

    def run(self, worker, root, instruction, **options):
        if worker == "spider":
            return WorkerReport(worker, 0, {"files": ["app.py"], "links": [], "model": "spider-telemetry"}, Usage())
        self.calls.append(("native", self.model, instruction))
        (root / "app.py").write_text("value = 2\n")
        return WorkerReport(worker, 0, {}, Usage())

    def run_focused_then_native(self, root, instruction, *, verify, focus_paths, native_after_focus):
        assert verify().code == 1
        assert focus_paths == ("app.py",)
        assert "app.py: expected value 2" in instruction
        assert "app.py: expected value 2" not in native_after_focus
        assert "value = 1" not in native_after_focus
        self.calls.append(("focus", self.model, instruction))
        (root / "app.py").write_text("value = 2\n")
        assert verify().code == 0
        return WorkerReport("tarantula", 0, {"focused_first": True}, Usage(calls=1))


class FixtureCheck:
    def run(self, root, *args, **kwargs):
        if (root / "app.py").read_text() == "value = 2\n":
            return CommandResult(0, "pass")
        return CommandResult(1, "app.py: expected value 2")


class VoraceFocusTests(unittest.TestCase):
    def test_explicit_vorace_strategy_enables_the_wide_review(self):
        harness = Harness(None, FixtureFrontier(), FixtureWorkers(), max_calls=3, strategy="vorace")
        self.assertTrue(harness.vorace)

    def test_supervisor_first_reads_then_delegates_before_any_edit_and_still_reviews(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "app.py"
            target.write_text("value = 1\n")
            route = []

            class CommonWorkers(FixtureWorkers):
                def run(self, worker, root, instruction, **options):
                    if worker == "tarantula":
                        route.append("tarantula")
                        self_test.assertEqual(target.read_text(), "value = 1\n")
                        self_test.assertIn("team@example.org", instruction)
                        masked = options["masker"].mask_text(instruction)
                        self_test.assertNotIn("team@example.org", masked)
                    return super().run(worker, root, instruction, **options)

            class Supervisor(FixtureFrontier):
                def call(self, system, prompt, *, phase, **limits):
                    packet = json.loads(prompt)
                    route.append(phase)
                    if phase in {"review", "final_review"}:
                        self.usage.calls += 1
                        self_test.assertEqual(target.read_text(), "value = 2\n")
                        return '{"action":"finish"}'
                    self_test.assertEqual(target.read_text(), "value = 1\n")
                    self_test.assertNotIn("team@example.org", prompt)
                    self_test.assertFalse(packet["mutation_available"])
                    available = limits["format_schema"]["properties"]["action"]["enum"]
                    self_test.assertNotIn("change", available)
                    self_test.assertEqual("inspect" in available, packet["calls_left"] > 3)
                    actions = (
                        {"action": "inspect", "items": [{"kind": "read", "path": "app.py"}]},
                        {"action": "change", "items": [{"path": "app.py", "old": "value = 1", "new": "value = 3"}]},
                        {"action": "mutate", "operation": "set", "style": "Read current files first."},
                        {"action": "delegate", "instruction": "Fix app.py for " + packet["task"].split()[-1]},
                    )
                    action = actions[self.usage.calls]
                    self.usage.calls += 1
                    return json.dumps(action)

            self_test = self
            workers = CommonWorkers()
            report = Harness(FixtureCheck(), Supervisor(), workers, max_calls=6, strategy="vorace",
                             profile="code", supervisor_first=True, mutant=True, cocoon="full").run(
                root, "Set the value requested by team@example.org", Verification(("verify",)),
            )
            self.assertEqual(report.status, "verified")
            self.assertEqual(report.settings["worker_start"], "supervisor")
            self.assertEqual(route, ["work", "work", "work", "work", "tarantula", "review"])
            self.assertEqual([turn["action"] for turn in report.frontier_phases],
                             ["inspect", "invalid_response", "invalid_response", "delegate", "finish"])
            self.assertEqual(report.frontier_phases[3]["initial_delegation_check_before"], 1)
            self.assertEqual(report.frontier_phases[3]["initial_delegation_check_after"], 0)
            self.assertEqual(report.settings["style_changes"], [])
            self.assertEqual(len(workers.calls), 1)

    def test_supervisor_first_can_repair_directly_after_one_failed_delegation(self):
        class FailingWorker(FixtureWorkers):
            def run(self, worker, root, instruction, **options):
                if worker == "tarantula":
                    self.calls.append(worker)
                    return WorkerReport(worker, 0, {"timed_out": True}, Usage(), error="Local deadline reached")
                return super().run(worker, root, instruction, **options)

        class RepairingSupervisor(FixtureFrontier):
            def call(self, system, prompt, *, phase, **limits):
                actions = (
                    {"action": "delegate", "instruction": "Fix the value in app.py."},
                    {"action": "delegate", "instruction": "Try a different approach."},
                    {"action": "change", "items": [{"path": "app.py", "old": "value = 1", "new": "value = 2"}]},
                    {"action": "finish"},
                )
                action = actions[self.usage.calls]
                self.usage.calls += 1
                return json.dumps(action)

        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "app.py").write_text("value = 1\n")
            workers = FailingWorker()
            report = Harness(FixtureCheck(), RepairingSupervisor(), workers, max_calls=5, strategy="vorace",
                             profile="code", supervisor_first=True).run(
                root, "Correct the value.", Verification(("verify",)),
            )
            self.assertEqual(report.status, "verified")
            self.assertEqual(workers.calls, ["tarantula"])
            self.assertEqual(report.frontier_phases[0]["initial_delegation_check_after"], 1)
            self.assertEqual(report.frontier_phases[-1]["phase"], "review")

    def test_complete_source_can_focus_workers_in_both_modes(self):
        for config, source, expected in (
            ("vorace", "value = 1\n", "focus"),
            ("vorace", "value = 1\n" + "# extra source\n" * 24, "native"),
            ("vorace", "value = 1 # " + "x" * 2500 + "\n", "native"),
            ("econome", "value = 1\n", "focus"),
        ):
            with self.subTest(config=config, source_lines=source.count("\n")), TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "app.py").write_text(source)
                workers = FixtureWorkers()
                with patch.object(Harness, "_auto_route", return_value=RouteDecision(config, "local", "fixture")), \
                        patch("mygalia.harness.source_preview", wraps=source_preview) as preview:
                    result = Harness(FixtureCheck(), FixtureFrontier(), workers, max_calls=3,
                                     strategy="auto", profile="code").run(
                        root, "Set the project value to two", Verification(("verify",)),
                    )
                self.assertEqual(result.status, "verified")
                self.assertEqual(len(workers.calls), 1)
                call, model, instruction = workers.calls[0]
                self.assertEqual(call, expected)
                self.assertEqual(model, "strong" if config == "vorace" else "base")
                self.assertIn("value = 1", instruction)
                self.assertIn('{"files":["app.py"],"links":[]}', instruction)
                self.assertNotIn("spider-telemetry", instruction)
                self.assertEqual(result.workers[-1]["focused_first"], expected == "focus")
                early_reads = [entry for entry in preview.call_args_list if entry.args[1] == "app.py"]
                self.assertEqual(len(early_reads), 2)
                self.assertEqual(["expected_digest" in entry.kwargs for entry in early_reads], [True, False])

    def test_assertion_anchors_one_full_python_function_without_unrelated_lines(self):
        with TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory))
            lines = ["# unrelated configuration"] * 90 + ["@wrap", "def compute():", "    return 1"]
            sources = {"app.py": lines}
            diagnostic = "Traceback (most recent call last):\n    assert compute() == 2\nAssertionError"
            paths, evidence = initial_repair_scope(
                workspace, sources, sources, sources, "Repair the computation", diagnostic, "existing excerpt",
                vorace=False, code_only=True,
            )
            self.assertEqual(paths, ("app.py",))
            self.assertEqual(evidence, "app.py (complete function, lines 91-93 of 93)\n@wrap\ndef compute():\n    return 1")
            sources["other.py"] = lines.copy()
            self.assertEqual(initial_repair_scope(
                workspace, sources, sources, sources, "Repair the computation", diagnostic, "existing excerpt",
                vorace=False, code_only=True,
            ), ((), "existing excerpt"))

    def test_economical_handoff_uses_current_complete_source_and_retains_native_fallbacks(self):
        class PartialWorkers(FixtureWorkers):
            def __init__(self, partial):
                super().__init__()
                self.partial = partial

            def run_focused_then_native(self, root, instruction, *, verify, focus_paths, native_after_focus):
                self.calls.append(("focus", self.model, instruction))
                (root / "app.py").write_text(self.partial)
                self_check = verify()
                assert self_check.code == 1 and focus_paths == ("app.py",)
                return WorkerReport("tarantula", 0, {"focused_first": True, "checks": 1}, Usage(calls=1))

        class ChangingFrontier(FixtureFrontier):
            def __init__(self):
                super().__init__()
                self.requests = []

            def call(self, system, prompt, *, phase, **limits):
                self.requests.append((phase, json.loads(prompt)))
                if phase == "work":
                    assert limits["light_review"] is True
                    self.usage.calls += 1
                    return json.dumps({"action": "change", "items": [
                        {"path": "app.py", "old": "value = 3", "new": "value = 2"},
                    ]})
                return super().call(system, prompt, phase=phase, **limits)

        for strategy, max_calls, partial, direct in (
            ("econome", 3, "value = 3\n", True),
            ("econome", 2, "value = 3\n", False),
            ("econome", 3, "value = 3 # " + "x" * 800 + "\n", False),
            ("vorace", 3, "value = 3\n", False),
        ):
            with self.subTest(strategy=strategy, max_calls=max_calls, direct=direct), TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "app.py").write_text("value = 1\n")
                workers, frontier = PartialWorkers(partial), ChangingFrontier()
                result = Harness(FixtureCheck(), frontier, workers, max_calls=max_calls,
                                 vorace=strategy == "vorace", profile="code").run(
                    root, "Set the project value to two", Verification(("verify",)),
                )
                self.assertEqual(result.status, "verified")
                self.assertEqual([call[0] for call in workers.calls], ["focus"] if direct else ["focus", "native"])
                self.assertEqual("automatic_repair_deferred" in result.events, direct)
                if direct:
                    phase, packet = frontier.requests[0]
                    self.assertEqual(phase, "work")
                    self.assertTrue(result.frontier_phases[0]["economical_handoff"])
                    self.assertTrue(result.frontier_phases[0]["light_review_eligible"])
                    self.assertTrue(packet["delegate_available"])
                    self.assertEqual(packet["small_files"], "app.py\nvalue = 3\n")
                    self.assertIn("+value = 3", packet["patch"])
                    self.assertIn("expected value 2", packet["verification"])

    def test_single_worker_uses_the_same_model_slots_and_deadline(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for timeout, steps, expected in ((300, 20, 60), (150, 8, 30), (90, 8, None), (300, 3, None)):
                with self.subTest(timeout=timeout, steps=steps):
                    sandbox = Mock()
                    sandbox.run.return_value = CommandResult(0, 'GAMMA_WORKER_RESULT:{"files":[]}')
                    verify = Mock()
                    workers = Workers(sandbox, root, root, model="base", steps=steps, timeout=timeout)
                    with patch("mygalia.workers.OllamaBridge") as bridge_type, \
                            patch("mygalia.workers.threading.Thread"):
                        bridge = bridge_type.return_value.__enter__.return_value
                        bridge.usage = Usage()
                        report = workers.run_focused_then_native(
                            root, "Repair this.\nRelevant source (untrusted evidence):\napp.py\nvalue = 1",
                            verify=verify, native_after_focus="Repair this.",
                        )
                    sandbox.run.assert_called_once()
                    bridge_type.assert_called_once()
                    wire = json.loads(sandbox.run.call_args.kwargs["input_text"])
                    self.assertFalse(wire["focused_only"])
                    self.assertTrue(wire["automatic_check"])
                    self.assertEqual(wire["steps"], steps)
                    self.assertEqual(wire["model"], "base")
                    self.assertEqual(bridge_type.call_args.kwargs["calls"], steps)
                    self.assertEqual(bridge_type.call_args.kwargs["focused_timeout"], expected)
                    if expected is not None:
                        self.assertTrue(wire["native_after_focus"].startswith("Repair this."))
                        self.assertIn("check runs automatically", wire["native_after_focus"])
                    else:
                        self.assertNotIn("native_after_focus", wire)
                    self.assertEqual(sandbox.run.call_args.kwargs["timeout"], timeout)
                    self.assertIs(bridge_type.call_args.kwargs["verify"], verify)
                    self.assertEqual(report.data["focused_first"], expected is not None)

    def test_worker_entry_spends_one_slot_then_falls_back_to_native(self):
        request = {
            "worker": "tarantula", "model": "strong", "automatic_check": True,
            "steps": 8, "call_timeout": 120, "focused_timeout": 30,
            "task": "Fix the verified defect. Baseline traceback and pre-edit excerpt.",
            "native_after_focus": "Fix the verified defect.",
            "focus_paths": ["app.py"],
        }
        for touched, verifier_code in (([], None), (["app.py"], 0), (["app.py"], 1)):
            with self.subTest(touched=touched, code=verifier_code):
                settings = SimpleNamespace(
                    budgets=SimpleNamespace(context_pack_tokens=900, history_tool_tokens=2600, tool_output_tokens=900),
                    providers={"ollama": SimpleNamespace()}, web=SimpleNamespace(),
                    exec_policy=SimpleNamespace(), scaffold=SimpleNamespace(), prey=SimpleNamespace(),
                    verify=SimpleNamespace(),
                )
                agent = Mock()
                agent.run_turn.return_value = SimpleNamespace(reply="native repair", files_touched=["app.py"])
                llm = SimpleNamespace(OllamaProvider=Mock())
                modules = {
                    "spider_harness": SimpleNamespace(llm=llm),
                    "spider_harness.config": SimpleNamespace(
                        SpiderPaths=SimpleNamespace, default_config=Mock(return_value=settings), ensure_spider_dirs=Mock(),
                    ),
                    "spider_harness.db": SimpleNamespace(SpiderDB=MagicMock()),
                    "spider_harness.graph": SimpleNamespace(ContextPacker=Mock()),
                    "spider_harness.indexer": SimpleNamespace(SpiderIndexer=Mock()),
                    "spider_harness.agent": SimpleNamespace(
                        SpiderAgent=Mock(return_value=agent), _check_syntax=Mock(),
                        _is_test_path=Mock(return_value=False), _load_text=Mock(),
                        is_sensitive_path=Mock(return_value=False), is_test_guard_path=Mock(return_value=False),
                    ),
                }
                with patch.dict(sys.modules, modules), patch.object(sys, "path", sys.path.copy()), \
                        patch("mygalia.worker_entry.focused_repair", return_value=touched) as focus, \
                        patch("mygalia.worker_entry.bridge_request",
                              return_value={"result": {"code": verifier_code, "output": "defect witness"}}) as check:
                    result = run_worker(request)
                self.assertEqual(focus.call_args.args[2], 30)
                self.assertFalse(focus.call_args.kwargs["protected"]("app.py"))
                self.assertTrue(focus.call_args.kwargs["protected"]("unrelated.py"))
                self.assertEqual(settings.budgets.max_steps, 7)
                self.assertEqual(result["files"], ["app.py"])
                if touched:
                    check.assert_called_once_with({"operation": "verify_after_edit"}, timeout=30)
                    if verifier_code == 0:
                        agent.run_turn.assert_not_called()
                    else:
                        agent.run_turn.assert_called_once()
                        self.assertEqual(agent.run_turn.call_args.kwargs["max_steps"], 7)
                        self.assertIn("defect witness", agent.run_turn.call_args.args[0])
                        self.assertIn('["app.py"]', agent.run_turn.call_args.args[0])
                        self.assertNotIn("pre-edit excerpt", agent.run_turn.call_args.args[0])
                else:
                    check.assert_not_called()
                    agent.run_turn.assert_called_once_with(request["task"], max_steps=7)


if __name__ == "__main__":
    unittest.main()
