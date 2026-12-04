from copy import deepcopy
from dataclasses import dataclass
import re
import unittest

from mygalia.worker_entry import EditCheckpoint, OPERATOR_VERIFY, compact_repeated_reads, use_operator_verification


FIRST = "b7dea55b-38f2-4c79-a730-80c21be54f1f"
SECOND = "55b20cfb-4036-4d55-ae72-3e6ba261927f"
FILE = "workflow.py"
READ = "[workflow.py lines 1-3/3]\n1: def workflow():\n2:     status = 'pending'\n3:     return status"
NOTICE = (f"[DUPLICATE_BLOCKED] Identical 'fs' call already ran (uuid={FIRST}, status=succeeded); "
          "not executed again. Its result is repeated below.\n")


def format_envelope(identifier, tool, body):
    return f"<{identifier} {tool}>{body}</{identifier}>"


def parse_envelope(content):
    match = re.fullmatch(r"<([0-9a-f-]{36}) ([a-z]+)>(.*)</\1>", content, re.DOTALL)
    return match.groups() if match else None


def batch(*actions):
    return {"role": "assistant", "tool_calls": [
        {"type": "function", "function": {"name": "fs", "arguments": {"action": action, "path": FILE}}}
        for action in actions
    ]}


def result(identifier, body, tool="fs"):
    return {"role": "tool", "tool_name": tool, "content": format_envelope(identifier, tool, body)}


def compact(payload):
    return compact_repeated_reads(payload, parse_envelope=parse_envelope, format_envelope=format_envelope)


class WorkerReadDedupTests(unittest.TestCase):
    def test_complete_match_keeps_explicit_reference_and_checkpoint_feedback(self):
        first = result(FIRST, READ + "\nOriginal read annotation")
        duplicate = result(SECOND, NOTICE + READ + "\n[JIT_HINT] Choose a different action")
        payload = {"messages": [batch("read"), first, batch("read"), duplicate], "tools": [{"type": "function"}]}
        original = deepcopy(payload)
        optimized = compact(payload)
        self.assertEqual(payload, original)
        self.assertEqual(optimized["messages"][:3], original["messages"][:3])
        _, _, body = parse_envelope(optimized["messages"][-1]["content"])
        self.assertIn(f"uuid={FIRST}", body)
        self.assertIn("complete earlier read", body)
        self.assertIn("[JIT_HINT] Choose a different action", body)
        self.assertNotIn(READ, body)
        self.assertEqual(optimized["tools"], original["tools"])

        checkpoint = EditCheckpoint(parse_envelope=parse_envelope, format_envelope=format_envelope)
        checkpoint.dirty = True
        outgoing = checkpoint.before_chat(optimized, lambda: {"code": 1, "output": "Retain the latest diagnostic"})
        identifier, tool, checked = parse_envelope(outgoing["messages"][-1]["content"])
        self.assertEqual((identifier, tool), (SECOND, "fs"))
        self.assertTrue(checked.startswith(body))
        self.assertIn("Retain the latest diagnostic", checked)
        self.assertEqual(outgoing["messages"][1], first)

    def test_operator_control_replaces_guesses_and_runs_once_for_a_mutating_batch(self):
        @dataclass
        class Call:
            name: str
            arguments: dict

        plan = {"steps": ["edit"], "verify_command": "python -m unittest invented_test"}
        edit = {"action": "edit", "path": FILE, "verify_command": plan["verify_command"]}
        diagnostic = {"command": "python -m unittest selected_test"}
        original = {"message": {"tool_calls": [
            {"function": {"name": name, "arguments": args}}
            for name, args in (("plan", plan), ("fs", edit), ("exec", diagnostic))
        ]}}
        normalized = use_operator_verification(original)
        new_plan, new_edit, other = (item["function"]["arguments"] for item in normalized["message"]["tool_calls"])
        self.assertEqual(new_plan, {**plan, "verify_command": OPERATOR_VERIFY})
        self.assertEqual(new_edit, {**edit, "verify_command": OPERATOR_VERIFY})
        self.assertIs(other, diagnostic)
        self.assertEqual(edit["verify_command"], "python -m unittest invented_test")

        checkpoint = EditCheckpoint()
        executed = []

        def execute(call):
            executed.append(call.arguments)
            return ("applied", "succeeded", call.name == "fs", False)

        checkpoint.execute(execute, Call("plan", plan))
        checkpoint.execute(execute, Call("fs", new_edit))
        checkpoint.execute(execute, Call("fs", new_edit))
        self.assertEqual(executed, [new_plan, {"action": "edit", "path": FILE}, {"action": "edit", "path": FILE}])
        checks = iter([{"code": 1, "output": "known failure"}])
        outgoing = checkpoint.before_chat({"messages": [result(FIRST, "applied")]}, lambda: next(checks))
        self.assertIn("known failure", outgoing["messages"][-1]["content"])
        self.assertFalse(checkpoint.dirty)

    def test_falls_back_when_first_result_is_absent_shortened_or_different(self):
        duplicate = result(SECOND, NOTICE + READ)
        for earlier in (None, "[tool summary] old read compacted", READ.replace("pending", "updated"),
                        READ.replace("3:     return status", "3:     return [line cut]"),
                        "[workflow.py lines 1-2/3]\n1: def workflow():\n2:     status = 'pending'"):
            with self.subTest(earlier=earlier):
                original = [] if earlier is None else [batch("read"), result(FIRST, earlier)]
                payload = {"messages": [*original, batch("read"), duplicate]}
                self.assertIs(compact(payload), payload)

    def test_preserves_other_tool_outputs_partial_reads_and_mutation_boundaries(self):
        first = result(FIRST, READ)
        duplicate = result(SECOND, NOTICE + READ)
        before_edit = {"messages": [batch("read"), first, batch("edit"),
                                    result("0ee5c627-9162-4c0c-81fc-d37bb3fdd61e", "Edited source"),
                                    batch("read"), duplicate]}
        mixed = {"messages": [batch("read", "replace_lines"), first, batch("read"), duplicate]}
        unrelated = {"messages": [batch("read"), first, batch("read"), result(SECOND, NOTICE + READ, tool="exec")]}
        partial = READ.replace("lines 1-3/3", "lines 1-3/4")
        partial_twice = {"messages": [batch("read"), result(FIRST, partial), batch("read"),
                                      result(SECOND, NOTICE + partial)]}
        for payload in (before_edit, mixed, unrelated, partial_twice):
            with self.subTest(payload=payload):
                self.assertIs(compact(payload), payload)
