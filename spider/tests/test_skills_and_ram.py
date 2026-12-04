"""Tests for 4D RAM process tracking/reaping, fresh-context SkillWeaver, 3-tier gating & verify discovery."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

from spider_harness.agent import SpiderAgent
from spider_harness.config import SpiderPaths, default_config, ensure_spider_dirs
from spider_harness.db import SpiderDB
from spider_harness.graph import ContextPacker, suggest_verify_command
from spider_harness.indexer import SpiderIndexer
from spider_harness.llm import LLMResponse, LLMToolCall, MockLLMProvider
from spider_harness.skills import SkillWeaver, select_skill_sections_bm25
from spider_harness.timeline import _pid_alive


class TestSkillsAndRAM(unittest.TestCase):
    def test_background_process_reaped_on_time_rewind_and_turn_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("X = 1\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = False
            cfg.budgets.require_verify_after_edit = False

            seen_messages: list[list[dict]] = []

            def handler(messages, tools, _json_mode):
                if not tools:
                    return LLMResponse(content="{}")
                seen_messages.append([dict(m) for m in messages])
                st = len(seen_messages)
                if st == 1:
                    # Spawn a long sleep in background during branch 1
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="bg1",
                                name="exec",
                                arguments={
                                    "command": f"{sys.executable} -c \"import time; time.sleep(60)\"",
                                    "background": True,
                                },
                            )
                        ]
                    )
                if st == 2:
                    # Consecutive failures trigger [TIME_REWIND] -> must reap bg1 PID!
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="f1",
                                name="fs",
                                arguments={"action": "edit", "path": "app.py", "target": "NOPE1", "replacement": "a"},
                            )
                        ]
                    )
                if st == 3:
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="f2",
                                name="fs",
                                arguments={"action": "edit", "path": "app.py", "target": "NOPE2", "replacement": "b"},
                            )
                        ]
                    )
                if st == 4:
                    self.assertIn("Reaped 1 process(es) from discarded attempt", messages[-1]["content"])
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="bg2",
                                name="exec",
                                arguments={
                                    "command": f"{sys.executable} -c \"import time; time.sleep(61)\"",
                                    "background": True,
                                },
                            )
                        ]
                    )
                return LLMResponse(content="Done cleanly with all temporary processes reaped.")

            provider = MockLLMProvider(handler=handler)
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, cfg, provider, auto_sync_before_turn=False)
                res = agent.run_turn("Test process reaping on rewind and turn end")

                self.assertEqual(res.rewinds, 1)
                self.assertEqual(len(res.processes_reaped), 2)
                for pid in res.processes_reaped:
                    self.assertFalse(_pid_alive(pid), f"Process {pid} leaked in RAM!")

    def test_timeout_terminates_isolated_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = False
            cfg.budgets.require_verify_after_edit = False

            seen: list[int] = []

            def handler(_messages, tools, _json_mode):
                if not tools:
                    return LLMResponse(content="{}")
                seen.append(1)
                if len(seen) == 1:
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="t1",
                                name="exec",
                                arguments={
                                    "command": f"{sys.executable} -c \"import time; time.sleep(30)\"",
                                    "timeout": 1,
                                },
                            )
                        ]
                    )
                return LLMResponse(content="Handled timeout safely.")

            provider = MockLLMProvider(handler=handler)
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, cfg, provider, auto_sync_before_turn=False)
                res = agent.run_turn("Run a slow command with timeout")
                self.assertEqual(len(res.processes_reaped), 1)
                self.assertFalse(_pid_alive(res.processes_reaped[0]))

    def test_skill_weaver_fresh_context_readonly_gating_and_bm25_sections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill_dir = root / ".spider" / "skills" / "jwt-hardening"
            skill_dir.mkdir(parents=True, exist_ok=True)
            skill_file = skill_dir / "SKILL.md"
            original_skill = (
                "---\nname: jwt-hardening\ndescription: JWT token signing and clock skew rules.\n---\n\n"
                "## Token Leeway Rules\n"
                "Always allow 5 seconds of clock skew leeway on HS256 JWT exp validation.\n\n"
                "## Unrelated Legacy Section\n"
                + ("Legacy SOAP XML serializer configuration instructions for batch exports. " * 20)
                + "\n"
            )
            skill_file.write_text(original_skill, encoding="utf-8")

            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()

            subagent_histories: list[int] = []

            def weave_handler(messages, _tools, json_mode):
                subagent_histories.append(len(messages))
                self.assertTrue(json_mode)
                # Fresh-context subagent must receive ONLY [system, user] (no main session history)
                self.assertEqual(len(messages), 2)
                return LLMResponse(
                    content='{"summary":"JWT signing, leeway, and HS256 validation rules.","keywords":["jwt","hs256","leeway","clock","skew","validation"],"themes":["security"]}'
                )

            provider = MockLLMProvider(handler=weave_handler)
            with SpiderDB(paths.db_file) as db:
                rep1 = SkillWeaver().weave(paths, db, cfg.skills, provider=provider, full=False)
                self.assertEqual(rep1.scanned, 1)
                self.assertEqual(rep1.ai_woven, 1)
                self.assertEqual(len(subagent_histories), 1)
                # Original SKILL.md stays 100% untouched (read-only guarantee)
                self.assertEqual(skill_file.read_text("utf-8"), original_skill)
                self.assertTrue((paths.skills_index_dir / "jwt-hardening.md").exists())

                # Second weave with unchanged sha256 costs 0 LLM tokens!
                rep2 = SkillWeaver().weave(paths, db, cfg.skills, provider=provider, full=False)
                self.assertEqual(rep2.unchanged, 1)
                self.assertEqual(len(subagent_histories), 1)

                # Tier 1 (< 2 shared keywords): ignored -> 0 tokens spent on skills
                p_none = ContextPacker().build_context_pack(
                    db, query="css color palette spacing", budget_tokens=600, skills_config=cfg.skills
                )
                self.assertNotIn("Relevant Skills", p_none.text)

                # Tier 2 (== 2 shared keywords): proposed in 1 line, not full body
                p_prop = ContextPacker().build_context_pack(
                    db, query="check jwt leeway setting", budget_tokens=600, skills_config=cfg.skills
                )
                self.assertIn("Available skill `jwt-hardening` (2 shared kw)", p_prop.text)
                self.assertNotIn("Legacy SOAP XML", p_prop.text)

                # Tier 3 (>= 3 shared keywords): auto-loaded via BM25 filtered sections only
                p_auto = ContextPacker().build_context_pack(
                    db,
                    query="hs256 jwt clock skew leeway validation",
                    budget_tokens=700,
                    skills_config=cfg.skills,
                )
                self.assertIn("#### Skill `jwt-hardening`", p_auto.text)
                self.assertIn("5 seconds of clock skew leeway", p_auto.text)
                self.assertNotIn("Legacy SOAP XML", p_auto.text)

                # Direct on-demand loading via ctx(skill=...)
                p_req = ContextPacker().build_context_pack(
                    db,
                    query="leeway",
                    budget_tokens=700,
                    skills_config=cfg.skills,
                    requested_skill="jwt-hardening",
                )
                self.assertIn("Token Leeway Rules", p_req.text)

                bm25_out = select_skill_sections_bm25(skill_file, "hs256 clock skew leeway", max_tokens=80)
                self.assertIn("Token Leeway Rules", bm25_out)
                self.assertNotIn("Legacy SOAP XML", bm25_out)

    def test_zero_token_import_graph_suggest_verify_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "tests").mkdir()
            (root / "src" / "__init__.py").write_text("", encoding="utf-8")
            (root / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            (root / "tests" / "test_calc.py").write_text(
                "import unittest\nfrom src.calc import add\n\nclass T(unittest.TestCase):\n    def test_x(self): self.assertEqual(add(1,2), 3)\n",
                encoding="utf-8",
            )
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                cmd = suggest_verify_command(db, root, ["src/calc.py"])
                self.assertEqual(cmd, "python3 -m unittest tests/test_calc.py")


if __name__ == "__main__":
    unittest.main()
