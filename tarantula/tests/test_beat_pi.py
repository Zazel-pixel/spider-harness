"""Offline verification tests for Tarantula-v2.1 Beat-Pi upgrades."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from spider_harness.agent import SpiderAgent
from spider_harness.config import SpiderPaths, default_config, ensure_spider_dirs, write_default_config
from spider_harness.db import SpiderDB
from spider_harness.indexer import SpiderIndexer
from spider_harness.llm import LLMResponse, MockLLMProvider
from spider_harness.markdown_store import encode_keyword_filename
from spider_harness.tool_tracker import format_tool_envelope
from tests.test_audit_regressions import Workspace, call


class BeatPiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._home = tempfile.TemporaryDirectory()
        self.addCleanup(self._home.cleanup)
        p = mock.patch.dict(os.environ, {"SPIDER_HOME": self._home.name})
        p.start()
        self.addCleanup(p.stop)

    def test_long_nested_path_card_avoids_errno36_and_collisions(self) -> None:
        prefix = "exp_data/evals/" + ("very_long_segment_" * 11)
        p1 = f"{prefix}/cooldown_alpha_weight_heavy_run_001.json"
        p2 = f"{prefix}/cooldown_beta_weight_heavy_run_002.json"
        f1 = encode_keyword_filename(p1)
        f2 = encode_keyword_filename(p2)
        self.assertLessEqual(len(f1.encode("utf-8")), 180)
        self.assertLessEqual(len(f2.encode("utf-8")), 180)
        self.assertNotEqual(f1, f2)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in (p1, p2):
                fp = root / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text('{"ok": true}\n', encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            write_default_config(paths, cfg)
            with SpiderDB(paths.db_file) as db:
                rep = SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
            self.assertEqual(rep.scanned_files, 2)
            self.assertTrue((paths.files_dir / f1).is_file())
            self.assertTrue((paths.files_dir / f2).is_file())

    def test_zero_post_turn_llm_calls_when_ai_index_disabled_by_default(self) -> None:
        cfg_default = default_config()
        self.assertFalse(cfg_default.budgets.ai_index)
        self.assertFalse(cfg_default.budgets.require_plan)
        self.assertEqual(cfg_default.budgets.history_tool_tokens, 8000)

        ws = Workspace({"m.py": "VAL = 1\n"})
        self.addCleanup(ws.close)
        seen_non_tool: list[list[dict]] = []
        script = [
            LLMResponse(tool_calls=[call("c1", "fs", action="write", path="a.py", content="A = 1\n")]),
            LLMResponse(tool_calls=[call("c2", "fs", action="write", path="b.py", content="B = 2\n")]),
            LLMResponse(content="Done."),
        ]

        def h(msgs, tools, _jm):
            if not tools:
                seen_non_tool.append(msgs)
                return LLMResponse(content="{}")
            return script.pop(0) if script else LLMResponse(content="Done.")

        with SpiderDB(ws.paths.db_file) as db:
            res = SpiderAgent(ws.paths, db, ws.cfg, MockLLMProvider(handler=h), auto_sync_before_turn=True).run_turn(
                "Create a.py and b.py"
            )
        self.assertEqual(seen_non_tool, [])
        self.assertEqual(res.files_touched, ["a.py", "b.py"])

    def test_before_finish_progress_gated_second_nudge(self) -> None:
        ws = Workspace({"m.py": "x = 1\n"})
        self.addCleanup(ws.close)
        ws.cfg.exec_policy.sandbox = "off"
        # Model makes tool call, gives unfinished answer, makes another tool call, still says unfinished -> gets 2nd nudge,
        # then finishes cleanly. Without an intervening tool call, 2nd nudge is NOT sent.
        script_with_progress = [
            LLMResponse(tool_calls=[call("c1", "exec", command="echo step1")]),
            LLMResponse(content="There is remaining work to handle step2. Shall I proceed?"),
            LLMResponse(tool_calls=[call("c2", "exec", command="echo step2")]),
            LLMResponse(content="The fix is still not complete."),
            LLMResponse(content="All finished and checked."),
        ]
        ws.run.__self__ if hasattr(ws.run, "__self__") else None
        from tests.test_audit_regressions import Scripted
        p1 = Scripted(script_with_progress)
        with SpiderDB(ws.paths.db_file) as db:
            res1 = SpiderAgent(ws.paths, db, ws.cfg, p1, auto_sync_before_turn=False, interactive=False).run_turn(
                "Implement step1 and step2"
            )
        self.assertEqual(len(p1.prompts), 5)
        self.assertIn("[BEFORE_FINISH]", p1.prompts[2])
        self.assertIn("[BEFORE_FINISH]", p1.prompts[4])
        self.assertEqual(res1.reply, "All finished and checked.")

        ws2 = Workspace({"m.py": "x = 1\n"})
        self.addCleanup(ws2.close)
        ws2.cfg.exec_policy.sandbox = "off"
        p2 = Scripted(
            [
                LLMResponse(tool_calls=[call("c1", "exec", command="echo step1")]),
                LLMResponse(content="Still not complete."),
                LLMResponse(content="Still not complete without tools."),
                LLMResponse(content="never reached"),
            ]
        )
        with SpiderDB(ws2.paths.db_file) as db:
            res2 = SpiderAgent(ws2.paths, db, ws2.cfg, p2, auto_sync_before_turn=False, interactive=False).run_turn(
                "Implement step1"
            )
        self.assertEqual(len(p2.prompts), 3)
        self.assertEqual(res2.reply, "Still not complete without tools.")

    def test_direct_edit_without_plan_and_optional_requirements_on_demand(self) -> None:
        ws = Workspace(
            {
                "calc.py": "def f(): return 1\n",
                "tests/test_calc.py": "import unittest, calc\nclass T(unittest.TestCase):\n    def test_f(self): self.assertEqual(calc.f(), 2)\n",
            }
        )
        self.addCleanup(ws.close)
        res, prov = ws.run(
            [
                LLMResponse(tool_calls=[call("c1", "fs", action="edit", path="calc.py", target="return 1", replacement="return 2")]),
                LLMResponse(content="Fixed calc.py."),
            ],
            "Fix calc.py",
        )
        self.assertFalse(any("[PLAN_REQUIRED]" in p for p in prov.prompts))
        self.assertTrue(res.verified)

    def test_history_tool_tokens_8000_keeps_medium_reads_intact(self) -> None:
        ws = Workspace({"m.py": "x = 1\n"})
        self.addCleanup(ws.close)
        with SpiderDB(ws.paths.db_file) as db:
            agent = SpiderAgent(ws.paths, db, ws.cfg, MockLLMProvider(), auto_sync_before_turn=False)
            msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
            for i in range(4):
                msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"c{i}", "name": "fs", "arguments": {"action": "read"}}]})
                msgs.append({"role": "tool", "tool_call_id": f"c{i}", "name": "fs", "content": format_tool_envelope(f"00000000-0000-0000-0000-00000000000{i}", "fs", "Z" * 3000)})
            before = json.dumps(msgs)
            agent._compact_mid_loop_messages(msgs)
            self.assertEqual(json.dumps(msgs), before)


if __name__ == "__main__":
    unittest.main()
