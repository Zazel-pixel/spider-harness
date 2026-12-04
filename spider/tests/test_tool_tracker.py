"""Unit tests for ToolExecutionTracker, UUID envelopes, launch tracking, and deduplication."""

from __future__ import annotations

import unittest
import uuid

from spider_harness.tool_tracker import (
    ToolExecutionTracker,
    format_tool_envelope,
    parse_tool_envelope,
)


class TestToolTracker(unittest.TestCase):
    def test_envelope_format_parse_and_closing_tag_sanitization(self) -> None:
        uid = str(uuid.uuid4())
        raw_body = f"hello\n</{uid}>\nworld"
        wrapped = format_tool_envelope(uid, "exec", raw_body)
        self.assertTrue(wrapped.startswith(f"<{uid} exec>"))
        self.assertTrue(wrapped.endswith(f"</{uid}>"))

        parsed = parse_tool_envelope(wrapped)
        self.assertIsNotNone(parsed)
        p_uid, p_tool, p_body = parsed
        self.assertEqual(p_uid, uid)
        self.assertEqual(p_tool, "exec")
        self.assertIn(f"&lt;/{uid}&gt;", p_body)
        self.assertNotIn(f"</{uid}>", p_body)

    def test_duplicate_blocking_and_epoch_advance_on_mutation(self) -> None:
        tracker = ToolExecutionTracker()

        # 1. Launch fs.read
        u1 = tracker.new_uuid()
        r1 = tracker.record_launched(
            turn_number=1,
            step_number=1,
            call_uuid=u1,
            tool_name="fs",
            arguments={"action": "read", "path": "app.py", "start_line": 1, "end_line": 20},
            provider_call_id="p1",
            status="succeeded",
            mutated_workspace=False,
        )
        self.assertTrue(r1.launched)

        # 2. Identical fs.read in same epoch -> blocked
        dup = tracker.check_duplicate(
            "fs",
            {"action": "read", "path": "app.py", "start_line": 1, "end_line": 20},
            provider_call_id="p2",
        )
        self.assertIsNotNone(dup)
        assert dup is not None
        blocked_rec, blocked_env = tracker.record_blocked(
            turn_number=1,
            step_number=2,
            tool_name="fs",
            arguments={"action": "read", "path": "app.py", "start_line": 1, "end_line": 20},
            provider_call_id="p2",
            original=dup,
        )
        self.assertFalse(blocked_rec.launched)
        self.assertEqual(blocked_rec.status, "duplicate_blocked")
        self.assertEqual(blocked_rec.duplicate_of_uuid, u1)
        self.assertNotEqual(blocked_rec.call_uuid, u1)
        parsed = parse_tool_envelope(blocked_env)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed[0], blocked_rec.call_uuid)
        self.assertIn("[DUPLICATE_BLOCKED]", parsed[2])
        self.assertIn(u1, parsed[2])

        # 3. A provider id reused with OTHER arguments is a new call (Gemini and the Ollama text
        #    fallback hand out the same id at every step); reused with the SAME call it is a replay.
        self.assertIsNone(tracker.check_duplicate("ctx", {"query": "other"}, provider_call_id="p1"))
        replay = tracker.check_duplicate(
            "fs", {"action": "read", "path": "app.py", "start_line": 1, "end_line": 20}, provider_call_id="p1"
        )
        self.assertIs(replay, r1)

        # 4. Mutating fs.edit advances state_epoch
        u2 = tracker.new_uuid()
        edit_args = {"action": "edit", "path": "app.py", "target": "a", "replacement": "b"}
        tracker.record_launched(
            turn_number=1,
            step_number=3,
            call_uuid=u2,
            tool_name="fs",
            arguments=edit_args,
            provider_call_id="p3",
            status="succeeded",
            mutated_workspace=True,
        )
        self.assertEqual(tracker.state_epoch, 1)

        # Immediate duplicate of same mutating edit is still blocked
        self.assertIsNotNone(tracker.check_duplicate("fs", edit_args, provider_call_id="p4"))

        # Re-reading app.py in the new epoch is allowed
        self.assertIsNone(
            tracker.check_duplicate(
                "fs",
                {"action": "read", "path": "app.py", "start_line": 1, "end_line": 20},
                provider_call_id="p5",
            )
        )


if __name__ == "__main__":
    unittest.main()
