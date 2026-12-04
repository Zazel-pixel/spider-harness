"""End-to-end tests for SpiderAgent: Plan-Execute-Verify, syntax guard, replace_lines, UUIDs, .errors.md & inline summary."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from spider_harness.agent import COMPACT_TOOLS, SpiderAgent
from spider_harness.cli import main as cli_main
from spider_harness.config import (
    MCPServerConfig,
    SpiderPaths,
    default_config,
    ensure_spider_dirs,
    write_default_config,
)
from spider_harness.db import SpiderDB
from spider_harness.llm import LLMResponse, LLMToolCall, MockLLMProvider
from spider_harness.markdown_store import (
    encode_keyword_filename,
    read_file_card,
    read_project_file,
    read_theme_card,
    read_turn_summary_card,
)
from spider_harness.tool_tracker import parse_tool_envelope


class TestAgentE2E(unittest.TestCase):
    def test_agent_loop_plan_gate_syntax_guard_verify_gate_and_inline_summary(self) -> None:
        mock_server = Path(__file__).resolve().parent / "mock_mcp_server.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "calc.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a - b\n",
                encoding="utf-8",
            )
            (root / "test_calc.py").write_text(
                "import unittest\nfrom calc import add\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(2, 3), 5)\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n",
                encoding="utf-8",
            )

            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = True  # this test is about the gate, optional since R6
            cfg.verify.final_check = False  # and about the model being asked to run the check itself
            cfg.budgets.ai_index = True  # and about the index built with the model
            cfg.mcp_servers["mock"] = MCPServerConfig(
                name="mock",
                transport="stdio",
                command=[sys.executable, "-u", str(mock_server)],
                timeout_seconds=10,
            )

            step_counter = {"agent_step": 0}
            observed_tool_messages: list[str] = []
            extra_summary_calls = {"count": 0}

            def agent_handler(messages, tools, json_mode):
                sys_prompt = messages[0]["content"]
                user_prompt = messages[-1]["content"]

                if "code indexer" in sys_prompt:
                    if "File: calc.py" in user_prompt:
                        return LLMResponse(
                            content=json.dumps(
                                {
                                    "summary": "Core arithmetic helper functions.",
                                    "keywords": ["calc", "addition", "arithmetic", "add"],
                                    "themes": ["business-calc"],
                                    "new_theme_methods": {
                                        "business-calc": "1. Run `python3 -m unittest test_calc.py` after edits."
                                    },
                                }
                            )
                        )
                    return LLMResponse(
                        content=json.dumps(
                            {
                                "summary": "Unit tests for the calc module.",
                                "keywords": ["unittest", "test", "calc", "add"],
                                "themes": ["business-calc"],
                                "new_theme_methods": {},
                            }
                        )
                    )

                if "technical lessons per theme" in sys_prompt:
                    return LLMResponse(
                        content=json.dumps(
                            {
                                "theme": "business-calc",
                                "title": "Subtraction instead of addition in add()",
                                "signature": "AssertionError: -1 != 5",
                                "cause": "Operator `-` used instead of `+`.",
                                "fix": "Replace `return a - b` with `return a + b`.",
                                "prevention": "Verify arithmetic operator with positive unit test.",
                                "critical": False,
                            }
                        )
                    )

                if "turn summaries" in sys_prompt:
                    extra_summary_calls["count"] += 1
                    return LLMResponse(content="{}")

                self.assertEqual(
                    [t["function"]["name"] for t in tools],
                    ["plan", "ctx", "fs", "exec", "mcp", "web"],
                )
                if messages[-1].get("role") == "tool":
                    observed_tool_messages.append(messages[-1]["content"])

                step_counter["agent_step"] += 1
                st = step_counter["agent_step"]
                if st == 1:
                    # Attempt edit before calling `plan` -> Plan Gate must block it!
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="tc_plan_gate",
                                name="fs",
                                arguments={
                                    "action": "edit",
                                    "path": "calc.py",
                                    "target": "return a - b",
                                    "replacement": "return a + b",
                                },
                            )
                        ]
                    )
                if st == 2:
                    self.assertIn("[PLAN_REQUIRED]", observed_tool_messages[-1])
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="tc_plan",
                                name="plan",
                                arguments={
                                    "steps": ["Run test_calc.py", "Fix calc.py", "Verify with unittest"],
                                    "verify_command": f"{sys.executable} -m unittest test_calc.py",
                                },
                            )
                        ]
                    )
                if st == 3:
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="tc1",
                                name="exec",
                                arguments={"command": f"{sys.executable} -m unittest test_calc.py"},
                            )
                        ]
                    )
                if st == 4:
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="tc2",
                                name="fs",
                                arguments={"action": "read", "path": "calc.py", "start_line": 1, "end_line": 10},
                            )
                        ]
                    )
                if st == 5:
                    # Intentional duplicate fs.read in same epoch -> blocked
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="tc3",
                                name="fs",
                                arguments={"action": "read", "path": "calc.py", "start_line": 1, "end_line": 10},
                            )
                        ]
                    )
                if st == 6:
                    # Broken Python syntax via replace_lines -> rejected at 0 tokens, logged to .errors.md
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="tc_bad_syn",
                                name="fs",
                                arguments={
                                    "action": "replace_lines",
                                    "path": "calc.py",
                                    "start_line": 2,
                                    "end_line": 2,
                                    "replacement": "    return (a + b",
                                },
                            )
                        ]
                    )
                if st == 7:
                    self.assertIn("SyntaxError", observed_tool_messages[-1])
                    # Valid fix via fs.replace_lines
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="tc4",
                                name="fs",
                                arguments={
                                    "action": "replace_lines",
                                    "path": "calc.py",
                                    "start_line": 2,
                                    "end_line": 2,
                                    "replacement": "    return a + b",
                                },
                            )
                        ]
                    )
                if st == 8:
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="tc5",
                                name="mcp",
                                arguments={
                                    "action": "call",
                                    "target": "mock.add_numbers",
                                    "arguments": {"a": 2, "b": 3},
                                },
                            )
                        ]
                    )
                if st == 9:
                    # Premature completion before running exec -> Verify Gate nudges!
                    return LLMResponse(content="Done editing calc.py.")
                if st == 10:
                    self.assertIn("[VERIFY_REQUIRED]", messages[-1]["content"])
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="tc6",
                                name="exec",
                                arguments={"command": f"{sys.executable} -m unittest test_calc.py"},
                            )
                        ]
                    )
                return LLMResponse(
                    content=(
                        "Bug fixed in calc.py: add(2, 3) now returns 5.\n"
                        "<spider_pair>\n"
                        "?: Fix add() in calc.py\n"
                        "=: add(2,3)==5\n"
                        "+: Fixed calc.py via replace_lines and verified tests.\n"
                        "-: none\n"
                        "!: calc.py verified by test_calc.py.\n"
                        "x: Optional rate limiter config still missing.\n"
                        "</spider_pair>"
                    )
                )

            provider = MockLLMProvider(handler=agent_handler)
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, cfg, provider)
                res = agent.run_turn("Fix calc.py and validate with tests")

                # Verify zero extra LLM calls for turn summary
                self.assertEqual(extra_summary_calls["count"], 0)
                self.assertIsNotNone(res.plan)
                assert res.plan is not None
                self.assertEqual(len(res.plan["steps"]), 3)

                for msg_content in observed_tool_messages:
                    parsed = parse_tool_envelope(msg_content)
                    self.assertIsNotNone(parsed, f"Expected UUID envelope, got: {msg_content!r}")

                # Verify duplicate fs.read blocked and post-edit exec launched
                blocked = [r for r in res.tool_executions if r.status == "duplicate_blocked"]
                self.assertEqual(len(blocked), 1)
                self.assertFalse(blocked[0].launched)

                db_rows = db.list_turn_tool_calls(res.turn_number)
                self.assertEqual(len(db_rows), len(res.tool_executions))

            self.assertIn("calc.py", res.files_touched)
            self.assertGreaterEqual(len(res.learned_errors), 1)
            self.assertEqual(res.reply, "Bug fixed in calc.py: add(2, 3) now returns 5.")
            self.assertNotIn("<spider_pair>", res.reply)
            self.assertNotIn("<spider_summary>", res.reply)
            self.assertIsNone(res.next_step)
            self.assertTrue((paths.root / res.summary_card.log_file).exists())

            sum_card = read_turn_summary_card(paths.turns_dir / "turn-0001.summary.md")
            self.assertEqual(sum_card.request_summary, "Fix add() in calc.py")
            self.assertEqual(sum_card.criteria, ["add(2,3)==5"])
            self.assertEqual(sum_card.remaining, "")
            self.assertEqual(sum_card.blockers, ["Optional rate limiter config still missing."])
            self.assertIn("calc.py verified by test_calc.py.", read_project_file(paths.project_file))

            # Verify AI keywords preserved at 0 extra LLM tokens after edit
            calc_card = read_file_card(paths.files_dir / encode_keyword_filename("calc.py"))
            self.assertEqual(calc_card.keyword_origin, "ai")
            self.assertIn("arithmetic", calc_card.keywords)

            # Verify dedicated theme error file `.spider/themes/business-calc.errors.md`
            err_file = paths.themes_dir / "business-calc.errors.md"
            self.assertTrue(err_file.exists())
            err_txt = err_file.read_text(encoding="utf-8")
            self.assertIn("SyntaxError", err_txt)
            self.assertIn("AssertionError", err_txt)
            self.assertIn("Optional rate limiter config still missing.", err_txt)

            theme_card = read_theme_card(paths.themes_dir / "business-calc.md")
            self.assertEqual(len(theme_card.errors), 3)

            self.assertEqual(len(COMPACT_TOOLS), 6)
            # The CLI now refuses a directory without `.spider/config.toml`: write one, as `spider init` does.
            write_default_config(paths, cfg)
            self.assertEqual(cli_main(["--root", tmp, "theme", "show", "business-calc"]), 0)

    def test_cli_init_ctx_and_stats_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("def hello():\n    return 'world'\n", encoding="utf-8")
            self.assertEqual(cli_main(["--root", tmp, "init"]), 0)
            self.assertEqual(cli_main(["--root", tmp, "sync", "--no-ai"]), 0)
            self.assertEqual(cli_main(["--root", tmp, "ctx", "hello", "--budget", "400"]), 0)
            self.assertEqual(cli_main(["--root", tmp, "stats"]), 0)


if __name__ == "__main__":
    unittest.main()
