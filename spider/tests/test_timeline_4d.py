"""Tests for 4D TimelineManager, dead-branch rewind + error preservation, [ACTION_REQUIRED], and fuzzy fs.edit."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from spider_harness.agent import SpiderAgent, _fuzzy_replace_unique, _request_requires_action
from spider_harness.config import SpiderPaths, default_config, ensure_spider_dirs
from spider_harness.db import SpiderDB
from spider_harness.llm import LLMResponse, LLMToolCall, MockLLMProvider
from spider_harness.timeline import TimelineManager


class TestTimeline4D(unittest.TestCase):
    def test_timeline_message_rewind_and_file_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("X = 1\n", encoding="utf-8")

            tm = TimelineManager()
            tm.mark_initial(msg_index=2)
            tm.capture_before_edit(root, "a.py", step=1, msg_index=2)
            (root / "a.py").write_text("X = 2\n", encoding="utf-8")
            tm.mark_verified(step=1, msg_index=4, root=root, files_touched=["a.py"])

            tm.capture_before_edit(root, "a.py", step=2, msg_index=4)
            (root / "a.py").write_text("X = 999\n", encoding="utf-8")
            tm.capture_before_edit(root, "new_file.py", step=2, msg_index=4)
            (root / "new_file.py").write_text("BAD = 1\n", encoding="utf-8")

            messages = [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "req"},
                {"role": "assistant", "content": "step1"},
                {"role": "tool", "content": "ok1"},
                {"role": "assistant", "content": "bad2"},
                {"role": "tool", "content": "fail2"},
                {"role": "assistant", "content": "bad3"},
                {"role": "tool", "content": "fail3"},
            ]
            pruned = tm.rewind_messages(
                messages,
                failed_summary="SyntaxError on X = 999",
                pivot_prompt="[BLOCKED_PIVOT] Try a simpler fix.",
            )
            self.assertEqual(pruned, 4)
            self.assertEqual(len(messages), 5)  # 4 kept up to verified cp + 1 rewind notice
            self.assertIn("[TIME_REWIND]", messages[-1]["content"])
            self.assertIn("SyntaxError on X = 999", messages[-1]["content"])
            self.assertIn("[BLOCKED_PIVOT]", messages[-1]["content"])

            restored = tm.rollback_files(root, to_verified=True)
            # `new_file.py` was created AFTER the verified checkpoint: going back to it removes the file.
            self.assertEqual(restored, ["a.py", "new_file.py"])
            self.assertEqual((root / "a.py").read_text("utf-8"), "X = 2\n")
            self.assertFalse((root / "new_file.py").exists())

            restored_init = tm.rollback_files(root, to_verified=False)
            self.assertIn("a.py", restored_init)
            self.assertEqual((root / "a.py").read_text("utf-8"), "X = 1\n")
            self.assertFalse((root / "new_file.py").exists())

    def test_fuzzy_replace_unique_handles_indentation_and_rejects_ambiguous(self) -> None:
        src = "def f():\n    x = 1\n    return x\n"
        out = _fuzzy_replace_unique(src, "x = 1", "x = 42")
        self.assertIsNotNone(out)
        assert out is not None
        self.assertIn("    x = 42\n", out)

        ambiguous = "def a():\n    return 1\n\ndef b():\n    return 1\n"
        self.assertIsNone(_fuzzy_replace_unique(ambiguous, "return 1", "return 2"))

    def test_request_requires_action_and_e2e_action_gate(self) -> None:
        self.assertTrue(_request_requires_action("Fix `cfg.py` and run `python3 -m unittest tests/test_cfg.py`"))
        self.assertFalse(_request_requires_action("Briefly inspect `src/cache/lru.py` without editing it."))
        self.assertFalse(_request_requires_action("What exact ARCHIVE_CODE did we set on turn 1?"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "cfg.py").write_text("FLAG = False\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = False
            cfg.budgets.require_verify_after_edit = True

            seen: list[list[dict]] = []

            def handler(messages, tools, _json_mode):
                if not tools:
                    return LLMResponse(content="{}")
                seen.append([dict(m) for m in messages])
                st = len(seen)
                if st == 1:
                    # Premature text-only reply with 0 tools called -> [ACTION_REQUIRED] must nudge!
                    return LLMResponse(content="Done, FLAG is now True.")
                if st == 2:
                    self.assertIn("[ACTION_REQUIRED]", messages[-1]["content"])
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="fix1",
                                name="fs",
                                arguments={
                                    "action": "edit",
                                    "path": "cfg.py",
                                    "target": "FLAG = False",
                                    "replacement": "FLAG = True",
                                    "verify_command": "python3 -c \"import cfg; assert cfg.FLAG is True\"",
                                },
                            )
                        ]
                    )
                return LLMResponse(content="Verified FLAG=True in cfg.py.")

            provider = MockLLMProvider(handler=handler)
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, cfg, provider, auto_sync_before_turn=False)
                res = agent.run_turn("Fix FLAG in `cfg.py` and test it")
                self.assertIn("cfg.py", res.files_touched)
                self.assertEqual((root / "cfg.py").read_text("utf-8"), "FLAG = True\n")
                self.assertEqual(len(seen), 3)

    def test_e2e_4d_rewind_on_consecutive_failures_preserves_error_and_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mod.py").write_text("def val():\n    return 1\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = False
            cfg.budgets.require_verify_after_edit = False

            seen_messages: list[list[dict]] = []

            def handler(messages, _tools, _json_mode):
                seen_messages.append([dict(m) for m in messages])
                st = len(seen_messages)
                if st == 1:
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="e1",
                                name="fs",
                                arguments={"action": "edit", "path": "mod.py", "target": "NONEXISTENT_1", "replacement": "x"},
                            )
                        ]
                    )
                if st == 2:
                    # 2nd consecutive failure -> triggers 4D [TIME_REWIND] + error preservation
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="e2",
                                name="fs",
                                arguments={"action": "edit", "path": "mod.py", "target": "NONEXISTENT_2", "replacement": "y"},
                            )
                        ]
                    )
                if st == 3:
                    # After rewind, dead branch messages were pruned & error preserved in prompt
                    self.assertIn("[TIME_REWIND]", messages[-1]["content"])
                    self.assertIn("[BLOCKED_PIVOT]", messages[-1]["content"])
                    self.assertLessEqual(len(messages), 3)
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="e3",
                                name="fs",
                                arguments={"action": "edit", "path": "mod.py", "target": "return 1", "replacement": "return 7"},
                            )
                        ]
                    )
                if st == 4:
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="rb1",
                                name="fs",
                                arguments={"action": "rollback"},
                            )
                        ]
                    )
                return LLMResponse(content="Rewound failed branch and rolled back cleanly.")

            provider = MockLLMProvider(handler=handler)
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, cfg, provider, auto_sync_before_turn=False)
                res = agent.run_turn("Update mod.py")
                self.assertEqual(res.rewinds, 1)
                self.assertIn("return 1", (root / "mod.py").read_text("utf-8"))
                err_file = paths.themes_dir / "general.errors.md"
                self.assertTrue(err_file.exists())
                self.assertIn("fs: Error fs.edit", err_file.read_text("utf-8"))

    def test_empty_target_returns_lines_and_verify_command_bypasses_plan_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sec.py").write_text("JWT_LEEWAY_SECONDS = 0\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = True
            cfg.budgets.require_verify_after_edit = True

            seen: list[list[dict]] = []

            def handler(messages, tools, _json_mode):
                if not tools:
                    return LLMResponse(content="{}")
                seen.append([dict(m) for m in messages])
                st = len(seen)
                if st == 1:
                    # Empty target with verify_command: bypasses Plan Gate AND returns numbered lines!
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="s1",
                                name="fs",
                                arguments={
                                    "action": "edit",
                                    "path": "sec.py",
                                    "replacement": "JWT_LEEWAY_SECONDS = 5",
                                    "verify_command": "python3 -c \"import sec; assert sec.JWT_LEEWAY_SECONDS == 5\"",
                                },
                            )
                        ]
                    )
                if st == 2:
                    self.assertIn("1: JWT_LEEWAY_SECONDS = 0", messages[-1]["content"])
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="s2",
                                name="fs",
                                arguments={
                                    "action": "edit",
                                    "path": "sec.py",
                                    "target": "JWT_LEEWAY_SECONDS = 0",
                                    "replacement": "JWT_LEEWAY_SECONDS = 5",
                                    "verify_command": "python3 -c \"import sec; assert sec.JWT_LEEWAY_SECONDS == 5\"",
                                },
                            )
                        ]
                    )
                return LLMResponse(content="Set JWT_LEEWAY_SECONDS = 5 and verified.")

            provider = MockLLMProvider(handler=handler)
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, cfg, provider, auto_sync_before_turn=False)
                res = agent.run_turn("Fix JWT leeway in sec.py")
                self.assertEqual(len(seen), 3)
                self.assertIsNotNone(res.plan)
                self.assertEqual((root / "sec.py").read_text("utf-8"), "JWT_LEEWAY_SECONDS = 5\n")

    def test_line_number_stripping_alias_tolerance_and_syntax_only_edit_in_two_calls(self) -> None:
        src = '"""Notes."""\nARCHIVE_CODE: str = "UNSET"\n'
        stripped = _fuzzy_replace_unique(
            src,
            '2: ARCHIVE_CODE: str = "UNSET"',
            '2: ARCHIVE_CODE: str = "SPIDER-9042"',
        )
        self.assertIsNotNone(stripped)
        assert stripped is not None
        self.assertIn('ARCHIVE_CODE: str = "SPIDER-9042"', stripped)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "notes.py").write_text(src, encoding="utf-8")
            (root / "scratch.py").write_text("X = 1\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = True
            cfg.budgets.require_verify_after_edit = True

            seen: list[list[dict]] = []

            def handler(messages, tools, _json_mode):
                if not tools:
                    return LLMResponse(content="{}")
                seen.append([dict(m) for m in messages])
                if len(seen) == 1:
                    # `content` alias with a `target`, file without any known test -> no [PLAN_REQUIRED]
                    # and no [VERIFY_REQUIRED] (nothing to run), but the turn is reported as unverified.
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="e1",
                                name="fs",
                                arguments={
                                    "action": "edit",
                                    "path": "notes.py",
                                    "target": 'ARCHIVE_CODE: str = "UNSET"',
                                    "content": 'ARCHIVE_CODE: str = "SPIDER-9042"',
                                },
                            )
                        ]
                    )
                return LLMResponse(content='Updated ARCHIVE_CODE to "SPIDER-9042".')

            provider = MockLLMProvider(handler=handler)
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, cfg, provider, auto_sync_before_turn=False)
                # Prompt mentions no verification/tests and notes.py has no linked test -> 2 LLM calls total
                res = agent.run_turn('Set `ARCHIVE_CODE = "SPIDER-9042"` in `notes.py`.')
                self.assertEqual(len(seen), 2)
                self.assertIn("SPIDER-9042", (root / "notes.py").read_text("utf-8"))
                self.assertEqual(res.rewinds, 0)
                self.assertFalse(res.verified)
                self.assertEqual(res.unverified_files, ["notes.py"])

                # An `edit` without `target` is refused: it used to overwrite the whole file silently.
                out_n, st_n, mut_n = agent._run_fs(
                    {"action": "edit", "path": "notes.py", "content": "X = 0\n"}, files_touched=[], active_themes=[]
                )
                self.assertEqual((st_n, mut_n), ("failed", False))
                self.assertIn("`target` is required", out_n)
                self.assertIn("SPIDER-9042", (root / "notes.py").read_text("utf-8"))

                # Also verify `fs.write` accepts `replacement` alias and `fs.edit` accepts `content` with `target`
                out_w, st_w, mut_w = agent._run_fs(
                    {"action": "write", "path": "scratch.py", "replacement": "X = 2\n"},
                    files_touched=[],
                    active_themes=[],
                )
                self.assertEqual((st_w, mut_w), ("succeeded", True))
                self.assertIn("File written", out_w)
                self.assertEqual((root / "scratch.py").read_text("utf-8"), "X = 2\n")

                out_e, st_e, mut_e = agent._run_fs(
                    {"action": "edit", "path": "scratch.py", "target": "X = 2", "content": "X = 3"},
                    files_touched=[],
                    active_themes=[],
                )
                self.assertEqual((st_e, mut_e), ("succeeded", True))
                self.assertEqual((root / "scratch.py").read_text("utf-8"), "X = 3\n")

    def test_successful_edit_with_failing_auto_verify_does_not_trigger_rewind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mod.py").write_text("def val():\n    return 1\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = False
            cfg.budgets.require_verify_after_edit = True

            seen: list[list[dict]] = []

            def handler(messages, tools, _json_mode):
                if not tools:
                    return LLMResponse(content="{}")
                seen.append([dict(m) for m in messages])
                st = len(seen)
                if st == 1:
                    # 1st failure: wrong target
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="s1",
                                name="fs",
                                arguments={"action": "edit", "path": "mod.py", "target": "NOPE", "replacement": "x"},
                            )
                        ]
                    )
                if st == 2:
                    # Edit SUCCEEDS (sets return 2), while verify_command expects 3 -> must NOT rewind away the traceback!
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="s2",
                                name="fs",
                                arguments={
                                    "action": "edit",
                                    "path": "mod.py",
                                    "target": "return 1",
                                    "replacement": "return 2",
                                    "verify_command": "python3 -c \"import mod; assert mod.val() == 3\"",
                                },
                            )
                        ]
                    )
                if st == 3:
                    # Traceback preserved without [TIME_REWIND]
                    self.assertNotIn("[TIME_REWIND]", messages[-1]["content"])
                    self.assertIn("[AUTO_VERIFY", messages[-1]["content"])
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="s3",
                                name="fs",
                                arguments={
                                    "action": "edit",
                                    "path": "mod.py",
                                    "target": "return 2",
                                    "replacement": "return 3",
                                    "verify_command": "python3 -c \"import mod; assert mod.val() == 3\"",
                                },
                            )
                        ]
                    )
                return LLMResponse(content="Updated val() to return 3 and verified.")

            provider = MockLLMProvider(handler=handler)
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, cfg, provider, auto_sync_before_turn=False)
                res = agent.run_turn("Update mod.py and test it")
                self.assertEqual(res.rewinds, 0)
                self.assertIn("return 3", (root / "mod.py").read_text("utf-8"))


if __name__ == "__main__":
    unittest.main()
