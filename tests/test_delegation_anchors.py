import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from mygalia.harness import Harness, Verification, action_signature, delegation_anchors
from mygalia.models import Usage
from mygalia.sandbox import CommandResult
from mygalia.workers import WorkerReport, Workers
from mygalia.workspace import Workspace


class FixtureFrontier:
    input_bytes = 4000

    def __init__(self, path="app.py"):
        self.usage = Usage()
        self.prompts = []
        self.actions = iter([
            {"action": "inspect", "items": [{"kind": "read", "path": path}]},
            {"action": "delegate", "instruction": "Repair `app.py` for the specified contract."},
            {"action": "stop"},
        ])

    def call(self, _system, prompt, **kwargs):
        self.prompts.append(json.loads(prompt))
        self.usage.calls += 1
        return json.dumps(next(self.actions))


class FixtureWorkers:
    def __init__(self):
        self.delegations = []
        self.masked_delegations = []

    def run(self, worker, *args, **kwargs):
        return WorkerReport(worker, 0, {}, Usage())

    def run_delegated_repair(self, root, instruction, *, focus_paths, verify, stop_on_pass, masker=None):
        assert stop_on_pass and verify().code == 1
        self.delegations.append((focus_paths, instruction))
        if masker is not None:
            self.masked_delegations.append(masker.mask_text(instruction))
        return WorkerReport("tarantula", 0, {}, Usage())


class DelegationAnchorTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "app.py").write_text("value = 1\n")
        (self.root / "unrelated.py").write_text("unrelated = True\n")
        self.workspace = Workspace(self.root)

    def test_only_actual_visible_current_reads_are_anchors(self):
        def result(path):
            action = {"action": "inspect", "items": [{"kind": "read", "path": path}]}
            signature = action_signature(action)
            return {signature: ("read", Harness._tools(self.workspace, action))}

        evidence = result("app.py")
        manifest = self.workspace.snapshot()
        observation = next(iter(evidence.values()))[1]
        self.assertEqual(delegation_anchors(self.workspace, "Repair app.py", evidence, observation, manifest),
                         (("app.py",), observation))
        for instruction, shown in (("Repair app.py", observation[:-2]),
                                   ("Repair app.py and unrelated.py", observation),
                                   ("Repair unrelated.py", observation)):
            self.assertEqual(delegation_anchors(self.workspace, instruction, evidence, shown, manifest), ((), ""))
        (self.root / "app.py").write_text("value = 2\n")
        self.assertEqual(delegation_anchors(self.workspace, "Repair app.py", evidence, observation, manifest), ((), ""))

        prefix = "# module comments\n" * 50
        (self.root / "app.py").write_text(prefix + "value = 1\n")
        manifest = self.workspace.snapshot()
        evidence = result("app.py")
        observation = next(iter(evidence.values()))[1]
        (self.root / "app.py").write_text(prefix + "value = 2\n")
        self.assertEqual(result("app.py"), evidence)
        self.assertEqual(delegation_anchors(self.workspace, "Repair app.py", evidence, observation, manifest), ((), ""))

    def test_harness_passes_only_seen_and_targeted_anchor_paths(self):
        for inspection, paths in (("app.py", ("app.py",)), ("unrelated.py", ())):
            with self.subTest(inspection=inspection):
                workers = FixtureWorkers()
                verifier = Mock()
                verifier.run.return_value = CommandResult(1, "")
                result = Harness(verifier, FixtureFrontier(inspection), workers, max_calls=4, profile="code").run(
                    self.root, "Repair the synthetic contract.", Verification(("fixture",)),
                )
                self.assertEqual(result.status, "stopped")
                self.assertEqual(result.events, ["inspect", "delegate", "stop"])
                self.assertEqual(len(workers.delegations), 1)
                applied_paths, instruction = workers.delegations[0]
                self.assertEqual(applied_paths, paths)
                self.assertEqual("app.py: Lines 1-1" in instruction, bool(paths))
                self.assertNotIn("unrelated = True", instruction)

    def test_vorace_delegates_the_complete_wide_read_received_with_cocoon(self):
        address = "review@example.test"
        source = "# A routing rule with explanatory context\n" * 15 + f'owner = "{address}"\nvalue = 1\n'
        (self.root / "app.py").write_text(source)
        self.assertTrue(480 < len(source.encode()) <= 1200)
        read = {"action": "inspect", "items": [{"kind": "read", "path": "app.py"}]}
        wide_result = Harness._tools(self.workspace, read, wide_read=True)
        self.assertIn("17: value = 1", wide_result)
        self.assertNotIn("17: value = 1", Harness._tools(self.workspace, read))
        frontier = FixtureFrontier()
        frontier.input_bytes = 8000
        workers = FixtureWorkers()
        verifier = Mock()
        verifier.run.return_value = CommandResult(1, "A repair is required")
        Harness(verifier, frontier, workers, max_calls=4, vorace=True, profile="code", cocoon="full").run(
            self.root, "Repair the synthetic contract.", Verification(("fixture",)),
        )

        shown = frontier.prompts[1]["observation"]
        self.assertIn("17: value = 1", shown)
        self.assertIn("__COCOON_", shown)
        self.assertNotIn(address, shown)
        paths, instruction = workers.delegations[0]
        self.assertEqual(paths, ("app.py",))
        self.assertIn(wide_result, instruction)
        self.assertEqual(len(workers.masked_delegations), 1)
        self.assertIn(shown, workers.masked_delegations[0])
        self.assertNotIn(address, workers.masked_delegations[0])

    def test_vorace_rejects_a_clipped_or_abbreviated_anchor(self):
        read = {"action": "inspect", "items": [{"kind": "read", "path": "app.py"}]}
        signature = action_signature(read)
        for source in ("# Broad inspection context\n" * 25, "# " + "x" * 1400 + "\nvalue = 1\n"):
            with self.subTest(source_bytes=len(source.encode())):
                (self.root / "app.py").write_text(source)
                result = Harness._tools(self.workspace, read, wide_read=True)
                observation = result if "Long line abbreviated." in result else result.rsplit("\n", 1)[0]
                self.assertEqual(delegation_anchors(self.workspace, "Repair app.py", {signature: ("read", result)},
                                                    observation, self.workspace.snapshot(), wide_read=True), ((), ""))

    def test_adapter_uses_one_budget_and_disables_unanchored_focus(self):
        sandbox = Mock()
        sandbox.run.return_value = CommandResult(0, 'GAMMA_WORKER_RESULT:{"files":[]}')
        workers = Workers(sandbox, self.root, self.root, model="base", repair_model="strong", steps=20, timeout=300)
        with patch("mygalia.workers.OllamaBridge") as bridge_type, \
                patch("mygalia.workers.threading.Thread"):
            bridge = bridge_type.return_value.__enter__.return_value
            bridge.usage = Usage()
            bridge.check_calls = 0
            options = {"verify": Mock(), "stop_on_pass": True}
            workers.run("tarantula", self.root, "Bare note.", repair=True, **options)
            marked = "Note.\n\nRelevant source (untrusted evidence):\napp.py\nvalue = 1"
            workers.run("tarantula", self.root, marked, repair=True, **options)
            workers.run_delegated_repair(self.root, marked, focus_paths=(), **options)
            workers.run_delegated_repair(self.root, marked, focus_paths=("app.py",), **options)
            workers.run("tarantula", self.root, "Workbook note.", repair=True, workbook_tools=True, **options)
        requests = [json.loads(call.kwargs["input_text"]) for call in sandbox.run.call_args_list]
        self.assertEqual([body["focused_timeout"] for body in requests], [None, 75, None, 45, 75])
        self.assertEqual([body["steps"] for body in requests], [20] * 5)
        self.assertEqual([call.kwargs["timeout"] for call in sandbox.run.call_args_list], [300] * 5)
        self.assertEqual(requests[2]["focus_paths"], [])
        self.assertEqual(requests[3]["focus_paths"], ["app.py"])
        self.assertTrue(all(not body["focused_only"] for body in requests))


if __name__ == "__main__":
    unittest.main()
