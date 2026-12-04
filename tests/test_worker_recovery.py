import ast
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from mygalia.models import ModelError, Usage
from mygalia.sandbox import CommandResult
from mygalia.worker_entry import focused_repair
from mygalia.workers import OllamaBridge, Workers


ROOT_CAUSE = "return 1"
FIXED = "return 2"


def check_syntax(path, content):
    try:
        ast.parse(content, filename=str(path))
    except SyntaxError:
        return "Invalid Python source"
    return None


class FocusedRepairTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.source = self.root / "example.py"
        self.source.write_text("def example():\n    return 1\n")
        self.native_edit = Mock()
        self.agent = SimpleNamespace(paths=SimpleNamespace(root=self.root), _run_fs=self.native_edit)

    def repair(self, edits):
        edit_reply = {"message": {"content": json.dumps({"edits": edits})}}
        with patch("mygalia.worker_entry.bridge_request", return_value=edit_reply) as chat:
            result = focused_repair(
                self.agent, "Fix the return value.", 10, protected=lambda path: path.startswith("test_"),
                read=Path.read_text, syntax=check_syntax,
            )
        self.assertEqual(chat.call_args.args[0]["operation"], "focused_repair")
        return result

    def test_exact_repair_uses_native_edit(self):
        def apply_native(args, touched, themes):
            self.assertEqual(args, {"action": "edit", "path": "example.py",
                                    "edits": [{"target": ROOT_CAUSE, "replacement": FIXED}]})
            touched.append("example.py")
            return "Edited", "succeeded", True

        self.native_edit.side_effect = apply_native
        edited = self.repair([{"path": "example.py", "target": ROOT_CAUSE, "replacement": FIXED}])
        self.assertEqual(edited, ["example.py"])
        self.native_edit.assert_called_once()

    def test_identity_entry_does_not_discard_an_exact_mutation(self):
        def apply_native(args, touched, themes):
            self.assertEqual(args, {"action": "edit", "path": "example.py",
                                    "edits": [{"target": ROOT_CAUSE, "replacement": FIXED}]})
            touched.append("example.py")
            return "Edited", "succeeded", True

        self.native_edit.side_effect = apply_native
        edited = self.repair([{"path": "example.py", "target": FIXED, "replacement": FIXED},
                              {"path": "example.py", "target": ROOT_CAUSE, "replacement": FIXED}])
        self.assertEqual(edited, ["example.py"])
        self.native_edit.assert_called_once()

    def test_identity_entries_cannot_authorize_an_invalid_batch(self):
        protected = self.root / "test_example.py"
        protected.write_text(self.source.read_text())
        alias = self.root / "alias.py"
        alias.symlink_to(self.source)
        noop = {"path": self.source.name, "target": FIXED, "replacement": FIXED}
        mutation = {"path": self.source.name, "target": ROOT_CAUSE, "replacement": FIXED}
        invalid_batches = {
            "no mutation": [noop],
            "stale anchor": [noop, {**mutation, "target": "return 9"}],
            "protected path": [mutation, {**noop, "path": protected.name}],
            "symlink": [mutation, {**noop, "path": alias.name}],
            "outside workspace": [mutation, {**noop, "path": "../example.py"}],
            "oversized text": [mutation, {**noop, "target": "x" * 8001, "replacement": "x" * 8001}],
        }
        for case, edits in invalid_batches.items():
            with self.subTest(case=case):
                self.assertEqual(self.repair(edits), [])
        self.native_edit.assert_not_called()

    def test_invalid_focused_batch_does_not_apply_earlier_edits(self):
        invalid = self.root / "other.py"
        invalid.write_text("value = 1\n")
        edits = [{"path": "example.py", "target": ROOT_CAUSE, "replacement": FIXED},
                 {"path": "other.py", "target": "value = 1", "replacement": "value ="}]
        self.assertEqual(self.repair(edits), [])
        self.native_edit.assert_not_called()
        self.assertIn(ROOT_CAUSE, self.source.read_text())

    def test_rejects_protected_file_and_symlink(self):
        protected = self.root / "test_example.py"
        protected.write_text(self.source.read_text())
        alias = self.root / "alias.py"
        alias.symlink_to(self.source)
        for path in (protected, alias):
            with self.subTest(path=path):
                self.assertEqual(self.repair([{"path": path.name, "target": ROOT_CAUSE, "replacement": FIXED}]), [])
        self.native_edit.assert_not_called()

    def test_bridge_keeps_focused_request_inside_existing_limits(self):
        bridge = object.__new__(OllamaBridge)
        bridge.focused_timeout, bridge.timeout, bridge.deadline = 10, 30, None
        bridge.model, bridge.context, bridge.output = "test", 2048, 512
        bridge.stop_on_pass, bridge.calls, bridge.usage = False, 1, Usage()
        request = {"operation": "focused_repair", "messages": [{"role": "user", "content": "repair"}]}
        with patch("mygalia.workers.http_json", return_value={
            "prompt_eval_count": 20, "eval_count": 5,
        }) as model:
            bridge.dispatch(request)
            self.assertEqual(model.call_args.kwargs["timeout"], 10)
            with self.assertRaises(ModelError):
                bridge.dispatch(request)
        model.assert_called_once()

    def test_public_focused_repair_uses_one_call_and_short_wall_budget(self):
        sandbox = Mock()
        sandbox.run.return_value = CommandResult(0, 'GAMMA_WORKER_RESULT:{"reply":"checked","files":[]}')
        verify = Mock()
        workers = Workers(sandbox, self.root, self.root, model="base", repair_model="repair",
                          steps=12, timeout=240)
        with patch("mygalia.workers.OllamaBridge") as bridge_type, patch("mygalia.workers.threading.Thread"):
            bridge = bridge_type.return_value.__enter__.return_value
            bridge.usage = Usage(calls=1)
            bridge.check_calls = 1
            report = workers.run_focused_repair(self.root, "Fix the return value.", verify=verify)
        wire = json.loads(sandbox.run.call_args.kwargs["input_text"])
        self.assertTrue(wire["focused_only"])
        self.assertTrue(wire["automatic_check"])
        self.assertEqual(wire["model"], "repair")
        self.assertEqual(wire["steps"], 1)
        self.assertEqual(sandbox.run.call_args.kwargs["timeout"], 75)
        self.assertTrue(sandbox.run.call_args.kwargs["protect_tests"])
        self.assertEqual(bridge_type.call_args.kwargs["calls"], 1)
        self.assertEqual(bridge_type.call_args.kwargs["focused_timeout"], 45)
        self.assertIs(bridge_type.call_args.kwargs["verify"], verify)
        self.assertEqual(report.data["step_limit"], 1)
        self.assertEqual(report.data["checks"], 1)
