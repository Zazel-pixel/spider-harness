"""Tests for Tarantula edition: lazy PreyEngine, traceback auto-enveloping, escalation ladder & adaptive scaffolding."""

from __future__ import annotations

import csv
import http.server
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from spider_harness.agent import SpiderAgent
from spider_harness.cli import _turn_exit_code, main as cli_main
from spider_harness.config import (
    MCPServerConfig,
    ProviderConfig,
    SpiderPaths,
    default_config,
    ensure_spider_dirs,
    load_config,
    write_default_config,
)
from spider_harness.db import SCHEMA_VERSION, SpiderDB
from spider_harness.graph import (
    ContextPacker,
    _extract_file_skeleton,
    _extract_targeted_symbol_excerpt,
    extract_code_symbols,
)
from spider_harness.indexer import SpiderIndexer
from spider_harness.llm import LLMResponse, LLMToolCall, MockLLMProvider, PIIRedactingProvider, build_provider
from spider_harness.mcp_bridge import HttpMCPClient, MCPBridgeError, StdioMCPClient
from spider_harness.pii import MODEL_NOTICE, PIIRedactor
from spider_harness.prey import (
    PreyEngine,
    extract_failing_test_names,
    extract_tarantula_prey,
    extract_traceback_frames,
    suggest_web_query_for_error,
)
from spider_harness.scaffold import (
    ModelScaffoldTracker,
    PROMPT_GUIDED,
    PROMPT_MINIMAL,
    TurnDisciplineMetrics,
    suggest_initial_tier,
)
from spider_harness.tokens import estimate_cost_usd
from spider_harness.tool_tracker import format_tool_envelope


class TestTarantula(unittest.TestCase):
    _spider_home_tmp: tempfile.TemporaryDirectory[str] | None = None
    _env_patcher: Any = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._spider_home_tmp = tempfile.TemporaryDirectory()
        cls._env_patcher = mock.patch.dict(os.environ, {"SPIDER_HOME": cls._spider_home_tmp.name})
        cls._env_patcher.start()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._env_patcher is not None:
            cls._env_patcher.stop()
        if cls._spider_home_tmp is not None:
            cls._spider_home_tmp.cleanup()

    def test_config_roundtrip_and_lazy_prey_idle_on_clean_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            (root / "test_app.py").write_text(
                "import unittest\nfrom app import VALUE\n"
                "class T(unittest.TestCase):\n"
                "    def test_v(self): self.assertEqual(VALUE, 2)\n",
                encoding="utf-8",
            )
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.prey.max_depth = 3
            cfg.scaffold.promote_after_clean_turns = 4
            write_default_config(paths, cfg)
            loaded = load_config(paths)
            self.assertEqual(loaded.prey.max_depth, 3)
            self.assertEqual(loaded.scaffold.promote_after_clean_turns, 4)

            SpiderIndexer().sync_paths = None  # no-op check not relied on
            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, loaded, provider=None, full=True)
                seen_prompts: list[str] = []

                def handler(messages, tools, _json_mode):
                    seen_prompts.append(messages[1]["content"])
                    st = len(seen_prompts)
                    if st == 1:
                        return LLMResponse(
                            tool_calls=[
                                LLMToolCall(
                                    id="c1",
                                    name="fs",
                                    arguments={
                                        "action": "edit",
                                        "path": "app.py",
                                        "target": "VALUE = 1",
                                        "replacement": "VALUE = 2",
                                        "verify_command": f"{sys.executable} -m unittest test_app.py",
                                    },
                                )
                            ]
                        )
                    return LLMResponse(content="Updated VALUE=2 and verified.")

                agent = SpiderAgent(paths, db, loaded, MockLLMProvider(handler=handler), auto_sync_before_turn=False)
                res = agent.run_turn("Set VALUE=2 in app.py and test it")
                self.assertTrue(res.verified)
                self.assertEqual(res.prey_nodes_count, 0)  # Lazy: never activated on a clean 1-shot run
                self.assertNotIn("Active Tarantula Prey Stack", seen_prompts[0])
                self.assertEqual(db.list_prey_nodes(), [])

    def test_traceback_auto_enveloping_large_file_and_multihop_imports_blocks_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 265-line module with a bug at line 140
            body = ["def filler_%d(): return %d\n" % (i, i) for i in range(1, 136)]
            body.append("def target_calc(x: int) -> int:\n")
            body.append("    return x - 1  # BUG around L137\n")
            body += ["def tail_%d(): return %d\n" % (i, i) for i in range(138, 266)]
            (root / "big_mod.py").write_text("".join(body), encoding="utf-8")
            (root / "secret_cfg.py").write_text("JWT_LEEWAY = 0\n", encoding="utf-8")
            (root / "auth_check.py").write_text(
                "from secret_cfg import JWT_LEEWAY\nfrom big_mod import target_calc\n"
                "def run_check(): return target_calc(5) + JWT_LEEWAY\n",
                encoding="utf-8",
            )
            (root / "test_combo.py").write_text(
                "import unittest\nfrom auth_check import run_check\n"
                "class T(unittest.TestCase):\n"
                "    def test_it(self): self.assertEqual(run_check(), 10)\n",
                encoding="utf-8",
            )
            (root / ".env").write_text("TOP_SECRET=supersecretvalue123\n", encoding="utf-8")

            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.prey.envelop_window_lines = 10
            cfg.prey.envelop_max_tokens = 600

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                fake_tb = (
                    'Traceback (most recent call last):\n'
                    f'  File "{root / "test_combo.py"}", line 4, in test_it\n'
                    '    self.assertEqual(run_check(), 10)\n'
                    f'  File "{root / "big_mod.py"}", line 137, in target_calc\n'
                    '    return x - 1\n'
                    f'  File "{root / ".env"}", line 1, in <module>\n'
                    'AssertionError: 4 != 10\n'
                )
                frames = extract_traceback_frames(fake_tb, root, allow_sensitive=False)
                frame_paths = [f[0] for f in frames]
                self.assertIn("big_mod.py", frame_paths)
                self.assertNotIn(".env", frame_paths)  # Sensitive file blocked

                prey = PreyEngine(paths, db, cfg.prey, turn_number=1, user_request="Fix test_combo")
                env1 = prey.envelop_failure(fake_tb, command="python3 -m unittest test_combo.py")
                self.assertIn("[PREY_ENVELOPE", env1)
                self.assertIn("level=1/3", env1)
                self.assertIn("137:     return x - 1", env1)
                self.assertIn("test_combo.py", env1)

                # Test 1-hop AST symbol matching when only test_combo fails with AssertionError mentioning target_calc
                tb_test_only = (
                    'Traceback (most recent call last):\n'
                    f'  File "{root / "test_combo.py"}", line 4, in test_it\n'
                    '    self.assertEqual(target_calc(5) + JWT_LEEWAY, 10)\n'
                    'AssertionError: 4 != 10\n'
                )
                prey2 = PreyEngine(paths, db, cfg.prey, turn_number=2, user_request="Fix test_combo")
                env_sym = prey2.envelop_failure(tb_test_only, command="python3 -m unittest test_combo.py")
                self.assertIn("secret_cfg.py", env_sym)  # 2-hop imported short config attached
                self.assertIn("target_calc", env_sym)  # Targeted AST function in 265-line file attached

                # Escalation levels L1 -> L2 -> L3 on same error signature -> reset to L1 on new error
                env2 = prey.envelop_failure("AssertionError: 5 != 10", command="python3 -m unittest test_combo.py")
                self.assertIn("level=2/3", env2)
                self.assertIn("<tarantula_prey>push:", env2)
                env3 = prey.envelop_failure("AssertionError: 9 != 10", command="python3 -m unittest test_combo.py")
                self.assertIn("level=3/3", env3)
                self.assertIn("defer:", env3)
                env_reset = prey.envelop_failure("TypeError: unsupported operand", command="python3 -m unittest test_combo.py")
                self.assertIn("level=1/3", env_reset)

    def test_prey_stack_bounds_revisit_nudge_and_unverified_deferred_exit_code(self) -> None:
        raw = (
            "Checking sub-problem.\n"
            "<tarantula_prey>\n"
            "push: Inspect helper timeout config\n"
            "defer: External staging down | workaround: Using mock fallback temporarily\n"
            "</tarantula_prey>"
        )
        clean, dirs = extract_tarantula_prey(raw)
        self.assertEqual(clean, "Checking sub-problem.")
        self.assertEqual(len(dirs), 2)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "svc.py").write_text("OK = False\n", encoding="utf-8")
            (root / "test_svc.py").write_text(
                "import unittest\nfrom svc import OK\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self): self.assertTrue(OK)\n",
                encoding="utf-8",
            )
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = False
            write_default_config(paths, cfg)
            cfg.prey.max_depth = 1
            cfg.prey.max_nodes = 2

            step_counter = {"n": 0}
            seen_msgs: list[str] = []

            def handler(messages, tools, _json_mode):
                if not tools:
                    return LLMResponse(content="{}")
                step_counter["n"] += 1
                seen_msgs.append(messages[-1]["content"])
                st = step_counter["n"]
                if st == 1:
                    return LLMResponse(
                        content="<tarantula_prey>push: Fix OK constant\npush: Too deep child</tarantula_prey>",
                        tool_calls=[
                            LLMToolCall(
                                id="f1",
                                name="fs",
                                arguments={
                                    "action": "edit",
                                    "path": "svc.py",
                                    "target": "OK = False",
                                    "replacement": "OK = True",
                                    "verify_command": f"{sys.executable} -m unittest test_svc.py",
                                },
                            )
                        ],
                    )
                if st == 2:
                    # Emit defer and try to stop immediately -> [PREY_REVISIT] must nudge!
                    return LLMResponse(
                        content="Temporarily deferred.\n<tarantula_prey>defer: SMTP mock | workaround: skipped live ping</tarantula_prey>"
                    )
                if st == 3:
                    # Revisit nudge fired! Even after another check, deferred node forces verified=False.
                    self.assertIn("[PREY_REVISIT]", messages[-1]["content"])
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="e1",
                                name="exec",
                                arguments={"command": f"{sys.executable} -m unittest test_svc.py"},
                            )
                        ]
                    )
                return LLMResponse(content="Tests pass, though deferred workaround remains open.")

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                agent = SpiderAgent(paths, db, cfg, MockLLMProvider(handler=handler), auto_sync_before_turn=False)
                res = agent.run_turn("Update svc.py and test it")
                self.assertTrue(res.deferred_prey)
                self.assertFalse(res.verified)
                self.assertEqual(_turn_exit_code(res), 2)
                self.assertIn("[PREY_CAP]", seen_msgs[1])

    def test_adaptive_scaffold_promotes_strong_models_demotes_on_discipline_and_ignores_task_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "cfg.py").write_text("FLAG = False\n", encoding="utf-8")
            (root / "test_cfg.py").write_text(
                "import unittest\nfrom cfg import FLAG\n"
                "class T(unittest.TestCase):\n"
                "    def test_flag(self): self.assertTrue(FLAG)\n",
                encoding="utf-8",
            )
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.scaffold.mode = "auto"
            cfg.scaffold.promote_after_clean_turns = 2
            cfg.scaffold.demote_after_discipline_turns = 2

            tracker = ModelScaffoldTracker()
            model_key = "anthropic:claude-sonnet-5.5"

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                self.assertEqual(tracker.resolve_tier(db, model_key, cfg.scaffold), "standard")
                # 2 clean verified tool turns -> promote standard -> minimal
                tracker.record_turn(db, model_key, TurnDisciplineMetrics(), cfg.scaffold, executed_tool=True, verified=True)
                prof = tracker.record_turn(db, model_key, TurnDisciplineMetrics(), cfg.scaffold, executed_tool=True, verified=True)
                self.assertEqual(prof["current_tier"], "minimal")
                self.assertEqual(tracker.tier_settings("minimal")["system_prompt"], PROMPT_MINIMAL)
                self.assertFalse(tracker.tier_settings("minimal")["enforce_plan_gate"])

                # Now simulate failing unit test (hard task) with 0 discipline errors via SpiderAgent:
                # Minimal tier allows editing directly WITHOUT Plan Gate, and failing test does NOT demote model!
                seen_sys: list[str] = []

                def sonnet_handler(messages, _tools, _json_mode):
                    seen_sys.append(messages[0]["content"])
                    if len(seen_sys) == 1:
                        # Direct edit WITHOUT calling `plan` (would fail in standard, allowed in minimal)
                        # Verify command fails once due to wrong guess, then fixes cleanly.
                        return LLMResponse(
                            tool_calls=[
                                LLMToolCall(
                                    id="m1",
                                    name="fs",
                                    arguments={
                                        "action": "edit",
                                        "path": "cfg.py",
                                        "target": "FLAG = False",
                                        "replacement": "FLAG = None",
                                        "verify_command": f"{sys.executable} -m unittest test_cfg.py",
                                    },
                                )
                            ]
                        )
                    if len(seen_sys) == 2:
                        self.assertIn("[PREY_ENVELOPE", messages[-1]["content"])
                        return LLMResponse(
                            tool_calls=[
                                LLMToolCall(
                                    id="m2",
                                    name="fs",
                                    arguments={
                                        "action": "edit",
                                        "path": "cfg.py",
                                        "target": "FLAG = None",
                                        "replacement": "FLAG = True",
                                        "verify_command": f"{sys.executable} -m unittest test_cfg.py",
                                    },
                                )
                            ]
                        )
                    return LLMResponse(content="Done.")

                class FakeSonnetProvider(MockLLMProvider):
                    kind = "anthropic"

                prov = FakeSonnetProvider(handler=sonnet_handler, model="claude-sonnet-5.5")
                agent = SpiderAgent(paths, db, cfg, prov, auto_sync_before_turn=False)
                res = agent.run_turn("Fix FLAG in cfg.py and run tests")
                self.assertTrue(res.verified)
                self.assertEqual(res.scaffold_tier, "minimal")
                self.assertEqual(seen_sys[0], PROMPT_MINIMAL)
                # Still minimal (not demoted by hard-task failure!)
                self.assertEqual(tracker.resolve_tier(db, model_key, cfg.scaffold), "minimal")

                # Discipline slips (malformed/duplicate/redundant reads) DO demote minimal -> standard -> guided
                tracker.record_turn(db, model_key, TurnDisciplineMetrics(malformed_tool_args=1), cfg.scaffold)
                prof2 = tracker.record_turn(db, model_key, TurnDisciplineMetrics(duplicate_blocks=1), cfg.scaffold)
                self.assertEqual(prof2["current_tier"], "standard")
                prof3 = tracker.record_turn(db, model_key, TurnDisciplineMetrics(malformed_tool_args=3), cfg.scaffold)
                self.assertEqual(prof3["current_tier"], "guided")
                self.assertEqual(tracker.tier_settings("guided")["system_prompt"], PROMPT_GUIDED)

    def test_cli_prey_list_clear_and_stats_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("X = 1\n", encoding="utf-8")
            self.assertEqual(cli_main(["--root", tmp, "init"]), 0)
            self.assertEqual(cli_main(["--root", tmp, "sync", "--no-ai"]), 0)
            self.assertEqual(cli_main(["--root", tmp, "prey", "list"]), 0)
            with SpiderDB(SpiderPaths.from_root(root).db_file) as db:
                db.upsert_prey_node({"id": "prey-1", "turn_number": 1, "goal": "Solve X", "status": "solved"})
                db.upsert_prey_node({"id": "prey-2", "turn_number": 1, "goal": "Defer Y", "status": "deferred", "workaround_note": "temp"})
            self.assertEqual(cli_main(["--root", tmp, "prey", "list"]), 0)
            self.assertEqual(cli_main(["--root", tmp, "prey", "clear"]), 0)
            with SpiderDB(SpiderPaths.from_root(root).db_file) as db:
                rem = db.list_prey_nodes()
                self.assertEqual([r["id"] for r in rem], ["prey-2"])
            self.assertEqual(cli_main(["--root", tmp, "prey", "clear", "--all"]), 0)
            self.assertEqual(cli_main(["--root", tmp, "stats"]), 0)

    def test_multi_failure_auto_split_partial_progress_survives_time_rewind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "rates.py").write_text("BUG_A = False\nBUG_B = False\n", encoding="utf-8")
            (root / "test_rates.py").write_text(
                "import unittest\nfrom rates import BUG_A, BUG_B\n\n"
                "class TRates(unittest.TestCase):\n"
                "    def test_bug_a(self):\n"
                "        self.assertTrue(BUG_A)\n\n"
                "    def test_bug_b(self):\n"
                "        self.assertTrue(BUG_B)\n",
                encoding="utf-8",
            )
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.max_steps = 12
            write_default_config(paths, cfg)

            vcmd = f"{sys.executable} -m unittest test_rates.py"
            seen_tool_outputs: list[str] = []
            step_counter = {"n": 0}

            def handler(messages, tools, _json_mode):
                if not tools:
                    return LLMResponse(content="{}")
                last_msg = messages[-1]["content"]
                if messages[-1].get("role") == "tool":
                    seen_tool_outputs.append(last_msg)
                step_counter["n"] += 1
                st = step_counter["n"]
                if st == 1:
                    # 2 failing tests -> auto-splits into 2 child prey nodes
                    return LLMResponse(tool_calls=[LLMToolCall(id="r1", name="exec", arguments={"command": vcmd})])
                if st == 2:
                    # Fix bug A; test_bug_b still fails -> monotonic progress checkpoint!
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="r2",
                                name="fs",
                                arguments={
                                    "action": "edit",
                                    "path": "rates.py",
                                    "target": "BUG_A = False",
                                    "replacement": "BUG_A = True",
                                    "verify_command": vcmd,
                                },
                            )
                        ]
                    )
                if st == 3:
                    # Wrong edit on BUG_B (consecutive_failures = 1)
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="r3",
                                name="fs",
                                arguments={
                                    "action": "edit",
                                    "path": "rates.py",
                                    "target": "BUG_B = False",
                                    "replacement": "BUG_B = None",
                                    "verify_command": vcmd,
                                },
                            )
                        ]
                    )
                if st == 4:
                    # Second failure without mutating workspace -> triggers [TIME_REWIND]
                    return LLMResponse(tool_calls=[LLMToolCall(id="r4", name="exec", arguments={"command": vcmd})])
                if st == 5:
                    # After [TIME_REWIND], BUG_A=True must STILL be on disk and BUG_B reverted to False!
                    disk = (root / "rates.py").read_text(encoding="utf-8")
                    self.assertIn("BUG_A = True", disk)
                    self.assertIn("BUG_B = False", disk)
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="r5",
                                name="fs",
                                arguments={
                                    "action": "edit",
                                    "path": "rates.py",
                                    "target": "BUG_B = False",
                                    "replacement": "BUG_B = True",
                                    "verify_command": vcmd,
                                },
                            )
                        ]
                    )
                return LLMResponse(content="Fixed both BUG_A and BUG_B cleanly.")

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                agent = SpiderAgent(paths, db, cfg, MockLLMProvider(handler=handler), auto_sync_before_turn=False)
                res = agent.run_turn("Fix failing tests in rates.py")
                self.assertTrue(res.verified)
                self.assertTrue(any("[PREY_PROGRESS]" in out for out in seen_tool_outputs))
                self.assertEqual((root / "rates.py").read_text(encoding="utf-8"), "BUG_A = True\nBUG_B = True\n")
                nodes = db.list_prey_nodes()
                self.assertTrue(any("Fix failing test: test_bug_a" in n["goal"] for n in nodes))
                self.assertTrue(any("Fix failing test: test_bug_b" in n["goal"] for n in nodes))
                self.assertTrue(all(n["status"] == "solved" for n in nodes))

    def test_query_ranked_skeleton_and_targeted_excerpt_on_large_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lines = ["# Large ledger module"]
            for i in range(1, 26):
                lines.append(f"def fee_tier_{i}(amount: float) -> float:")
                lines.append(f"    base = amount * {i * 0.001:.4f}")
                lines.append("    cap = 50.0")
                lines.append("    adj = base + 1.0")
                lines.append("    total = min(adj, cap)")
                lines.append("    # padding comment line 1")
                lines.append("    # padding comment line 2")
                lines.append("    # padding comment line 3")
                lines.append("    # padding comment line 4")
                lines.append("    return round(total, 2)\n")
            lines.extend(
                [
                    "def weighted_average(values: list[float], weights: list[float]) -> float:",
                    "    total_w = sum(weights)",
                    "    return sum(v * w for v, w in zip(values, weights)) / max(total_w, 1e-9)",
                    "",
                ]
            )
            (root / "ledger.py").write_text("\n".join(lines), encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            write_default_config(paths, cfg)

            skel = _extract_file_skeleton(root, "ledger.py", query="fix weighted_average calculation in ledger.py")
            self.assertIn("weighted_average", skel)
            self.assertLess(skel.index("weighted_average"), skel.index("fee_tier_1"))

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                pack = ContextPacker().build_context_pack(
                    db,
                    "fix weighted_average calculation in ledger.py",
                    budget_tokens=cfg.budgets.context_pack_tokens,
                    project_root=root,
                )
                self.assertIn("weighted_average", pack.text)
                self.assertIn("TARGETED SYMBOL EXCERPT", pack.text)

    def test_atomic_multi_edit_patch_and_rollback_on_bad_patch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            orig = "A = 1\nB = 2\nC = 3\n"
            (root / "mod.py").write_text(orig, encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            write_default_config(paths, cfg)

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                agent = SpiderAgent(paths, db, cfg, MockLLMProvider(), auto_sync_before_turn=False)
                touched: list[str] = []
                themes: list[str] = []
                # (a) Missing second target must roll back completely without touching A = 1
                res_bad_target, status_bad, mut_bad = agent._run_fs(
                    {
                        "action": "edit",
                        "path": "mod.py",
                        "edits": [
                            {"target": "A = 1", "replacement": "A = 10"},
                            {"target": "DOES_NOT_EXIST", "replacement": "X = 0"},
                        ],
                    },
                    touched,
                    themes,
                )
                self.assertEqual(status_bad, "failed")
                self.assertFalse(mut_bad)
                self.assertTrue(res_bad_target.startswith("Error fs.edit"))
                self.assertEqual((root / "mod.py").read_text(encoding="utf-8"), orig)

                # (b) SyntaxError introduced by patch #2 must roll back both patches atomically
                res_bad_syntax, status_syn, mut_syn = agent._run_fs(
                    {
                        "action": "edit",
                        "path": "mod.py",
                        "edits": [
                            {"target": "A = 1", "replacement": "A = 10"},
                            {"target": "C = 3", "replacement": "C = (3"},
                        ],
                    },
                    touched,
                    themes,
                )
                self.assertEqual(status_syn, "failed")
                self.assertFalse(mut_syn)
                self.assertIn("SyntaxError", res_bad_syntax)
                self.assertEqual((root / "mod.py").read_text(encoding="utf-8"), orig)

                # (c) Valid multi-patch edits A and C in 1 call
                res_ok, status_ok, mut_ok = agent._run_fs(
                    {
                        "action": "edit",
                        "path": "mod.py",
                        "edits": [
                            {"target": "A = 1", "replacement": "A = 10"},
                            {"target": "C = 3", "replacement": "C = 30"},
                        ],
                    },
                    touched,
                    themes,
                )
                self.assertEqual(status_ok, "succeeded")
                self.assertTrue(mut_ok)
                self.assertIn("File edited (2 patches): `mod.py`", res_ok)
                self.assertEqual((root / "mod.py").read_text(encoding="utf-8"), "A = 10\nB = 2\nC = 30\n")

    def test_batched_and_lazy_ai_indexing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("alpha.py", "beta.py", "gamma.py", "delta.py"):
                (root / name).write_text(f"def fn_{name[:-3]}():\n    return '{name}'\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.ai_index_batch_size = 6
            write_default_config(paths, cfg)

            batch_calls = {"n": 0}

            def batch_handler(messages, tools, _json_mode):
                _ = tools
                batch_calls["n"] += 1
                files_payload = {}
                for fname in ("alpha.py", "beta.py", "gamma.py", "delta.py"):
                    files_payload[fname] = {
                        "summary": f"Module {fname}",
                        "keywords": [fname[:-3], "module", "helper", "python"],
                        "themes": ["core-utils"],
                        "new_theme_methods": {"core-utils": "Keep helpers pure."},
                    }
                return LLMResponse(content=json.dumps({"files": files_payload}), tokens_in=120, tokens_out=80)

            prov = MockLLMProvider(handler=batch_handler, model="batch-mock")
            with SpiderDB(paths.db_file) as db:
                rep = SpiderIndexer().sync(paths, db, cfg, provider=prov, full=True)
                self.assertEqual(rep.ai_updated, 4)
                self.assertEqual(batch_calls["n"], 1)

                # Lazy AI indexing: 0 LLM calls on full-project scan, upgrades on targeted single-file sync
                cfg.budgets.lazy_ai_index = True
                (root / "epsilon.py").write_text("def fn_epsilon():\n    return 5\n", encoding="utf-8")
                rep_lazy = SpiderIndexer().sync(paths, db, cfg, provider=prov, full=False)
                self.assertEqual(rep_lazy.ai_updated, 0)
                self.assertGreaterEqual(rep_lazy.fallback_updated, 1)
                self.assertEqual(batch_calls["n"], 1)

                def single_handler(messages, tools, _json_mode):
                    _ = (messages, tools)
                    batch_calls["n"] += 1
                    return LLMResponse(
                        content=json.dumps(
                            {
                                "summary": "Epsilon helper",
                                "keywords": ["epsilon", "helper", "number", "python"],
                                "themes": ["core-utils"],
                            }
                        )
                    )

                prov_single = MockLLMProvider(handler=single_handler, model="batch-mock")
                rep_targeted = SpiderIndexer().sync(
                    paths, db, cfg, provider=prov_single, full=False, target_files=["epsilon.py"]
                )
                self.assertEqual(rep_targeted.ai_updated, 1)
                self.assertEqual(batch_calls["n"], 2)

            self.assertEqual(cli_main(["--root", tmp, "sync", "--lazy", "--no-ai"]), 0)
            self.assertEqual(cli_main(["--root", tmp, "sync", "--batch", "4", "--no-ai"]), 0)

    def test_cold_start_initial_tier_and_demotion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("X = 1\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.providers["mock"] = ProviderConfig(kind="mock", model="frontier-cold", initial_tier="minimal")
            cfg.default_provider = "mock"
            write_default_config(paths, cfg)
            loaded = load_config(paths)
            self.assertEqual(loaded.providers["mock"].initial_tier, "minimal")

            tracker = ModelScaffoldTracker()
            seen_sys: list[str] = []

            def cold_handler(messages, tools, _json_mode):
                if not tools:
                    return LLMResponse(content="{}")
                seen_sys.append(messages[0]["content"])
                return LLMResponse(content="All clear.")

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, loaded, provider=None, full=True)
                prov = MockLLMProvider(handler=cold_handler, model="frontier-cold")
                agent = SpiderAgent(paths, db, loaded, prov, auto_sync_before_turn=False)
                res = agent.run_turn("Summarize what app.py defines")
                self.assertEqual(res.scaffold_tier, "minimal")
                self.assertEqual(seen_sys[0], PROMPT_MINIMAL)
                prof = db.get_model_profile("mock:frontier-cold")
                self.assertIsNotNone(prof)
                self.assertEqual(prof["current_tier"], "minimal")

                # Discipline slips still demote a cold-started minimal model -> standard
                tracker.record_turn(
                    db,
                    "mock:frontier-cold",
                    TurnDisciplineMetrics(malformed_tool_args=1),
                    loaded.scaffold,
                    initial_tier="minimal",
                )
                prof2 = tracker.record_turn(
                    db,
                    "mock:frontier-cold",
                    TurnDisciplineMetrics(duplicate_blocks=1),
                    loaded.scaffold,
                    initial_tier="minimal",
                )
                self.assertEqual(prof2["current_tier"], "standard")

    def test_mcp_stdio_cursor_bwrap_and_http_sse_session_handshake(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stdio_srv_script = root / "mock_mcp_stdio.py"
            stdio_srv_script.write_text(
                "import json, sys\n"
                "for line in sys.stdin:\n"
                "    line = line.strip()\n"
                "    if not line:\n"
                "        continue\n"
                "    req = json.loads(line)\n"
                "    mid = req.get('id')\n"
                "    m = req.get('method')\n"
                "    if mid is None:\n"
                "        continue\n"
                "    if m == 'initialize':\n"
                "        res = {'protocolVersion': '2024-11-05', 'capabilities': {}}\n"
                "    elif m == 'tools/list':\n"
                "        cur = (req.get('params') or {}).get('cursor')\n"
                "        if not cur:\n"
                "            res = {'tools': [{'name': 't1', 'description': 'First', 'inputSchema': {'type': 'object'}}], 'nextCursor': 'page2'}\n"
                "        else:\n"
                "            res = {'tools': [{'name': 't2', 'description': 'Second', 'inputSchema': {'type': 'object'}}]}\n"
                "    elif m == 'tools/call':\n"
                "        res = {'content': [{'type': 'text', 'text': 'stdio:' + str((req.get('params') or {}).get('name'))}]}\n"
                "    else:\n"
                "        res = {}\n"
                "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': res}) + '\\n')\n"
                "    sys.stdout.flush()\n",
                encoding="utf-8",
            )

            srv_auto = MCPServerConfig(
                name="mockstdio",
                transport="stdio",
                command=[sys.executable, "-u", str(stdio_srv_script)],
                sandbox="auto",
                timeout_seconds=10,
            )
            client = StdioMCPClient(srv_auto, root, sandbox_ro_paths=(tmp,))
            try:
                tools = client.list_tools()
                self.assertEqual([t["name"] for t in tools], ["t1", "t2"])
                call_out = client.call_tool("t2", {})
                self.assertIn("stdio:t2", json.dumps(call_out))
            finally:
                client.close()

            srv_req = MCPServerConfig(
                name="mockreq",
                transport="stdio",
                command=[sys.executable, "-u", str(stdio_srv_script)],
                sandbox="required",
                timeout_seconds=10,
            )
            req_client = StdioMCPClient(srv_req, root)
            try:
                with mock.patch("spider_harness.config.bwrap_status", return_value=(None, "bwrap missing")):
                    with self.assertRaises(MCPBridgeError):
                        req_client.list_tools()
            finally:
                req_client.close()

            seen_session_hdrs: list[str] = []

            class MockHttpMCPHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format: str, *args) -> None:  # noqa: A002
                    return

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length") or "0")
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    method = body.get("method")
                    rid = body.get("id")
                    sess = self.headers.get("Mcp-Session-Id", "")
                    if method == "initialize":
                        payload = json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05"}}).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Mcp-Session-Id", "sess-123")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    seen_session_hdrs.append(f"{method}:{sess}")
                    if method == "notifications/initialized":
                        self.send_response(202)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if method == "tools/list":
                        cur = (body.get("params") or {}).get("cursor")
                        if not cur:
                            sse = (
                                "event: message\n"
                                + "data: "
                                + json.dumps(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": rid,
                                        "result": {
                                            "tools": [{"name": "h1", "description": "SSE tool", "inputSchema": {"type": "object"}}],
                                            "nextCursor": "p2",
                                        },
                                    }
                                )
                                + "\n\n"
                            ).encode("utf-8")
                            self.send_response(200)
                            self.send_header("Content-Type", "text/event-stream")
                            self.send_header("Content-Length", str(len(sse)))
                            self.end_headers()
                            self.wfile.write(sse)
                            return
                        payload = json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "result": {"tools": [{"name": "h2", "description": "JSON tool", "inputSchema": {"type": "object"}}]},
                            }
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    if method == "tools/call":
                        sse = (
                            "data: "
                            + json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"ok": True, "tool": body.get("params", {}).get("name")}})
                            + "\n\n"
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", str(len(sse)))
                        self.end_headers()
                        self.wfile.write(sse)

            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockHttpMCPHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                http_srv = MCPServerConfig(
                    name="mockhttp",
                    transport="http",
                    url=f"http://127.0.0.1:{port}/mcp",
                    timeout_seconds=10,
                )
                http_client = HttpMCPClient(http_srv)
                tools = http_client.list_tools()
                self.assertEqual([x["name"] for x in tools], ["h1", "h2"])
                call_res = http_client.call_tool("h1", {})
                self.assertEqual(call_res, {"ok": True, "tool": "h1"})
                self.assertIn("notifications/initialized:sess-123", seen_session_hdrs)
                self.assertIn("tools/list:sess-123", seen_session_hdrs)
                self.assertIn("tools/call:sess-123", seen_session_hdrs)
            finally:
                httpd.shutdown()
                httpd.server_close()
                t.join(timeout=2)

    def test_prey_test_to_source_map_and_multi_edit_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "tests").mkdir()
            (root / "src" / "__init__.py").write_text("", encoding="utf-8")
            (root / "src" / "rates.py").write_text(
                "def base_rate(w):\n    return 8.5 if w < 5.0 else 25.0\n\n"
                "def shipping_cost(w, z):\n    return round(base_rate(w) + 1.5, 2)\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_rates.py").write_text(
                "import unittest\nfrom src.rates import base_rate, shipping_cost\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_tier_limit_is_inclusive(self):\n        self.assertEqual(base_rate(5.0), 8.5)\n"
                "    def test_zone_factor_multiplies(self):\n        self.assertEqual(shipping_cost(1.0, 'national'), 12.75)\n",
                encoding="utf-8",
            )
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                prey = PreyEngine(paths, db, cfg.prey, turn_number=1, user_request="Fix rates.py")
                fake_err = (
                    f'File "{root / "tests" / "test_rates.py"}", line 6, in test_tier_limit_is_inclusive\n'
                    "FAIL: test_tier_limit_is_inclusive (tests.test_rates.T)\n"
                    "AssertionError: 25.0 != 8.5\n\n"
                    f'File "{root / "tests" / "test_rates.py"}", line 8, in test_zone_factor_multiplies\n'
                    "FAIL: test_zone_factor_multiplies (tests.test_rates.T)\n"
                    "AssertionError: 10.0 != 12.75\n"
                )
                env = prey.envelop_failure(fake_err, command="python3 -m unittest tests/test_rates.py")
                self.assertIn("[PREY_TEST_MAP]", env)
                self.assertIn("`test_tier_limit_is_inclusive` -> `src/rates.py:L1-2` (`base_rate`)", env)
                self.assertIn("`test_zone_factor_multiplies` -> `src/rates.py:L4-5` (`shipping_cost`)", env)
                self.assertIn("[PREY_MULTI_FIX]", env)
                self.assertIn("edits=[", env)

    def test_prey_l2_external_error_web_query_sanitizes_paths_and_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(
                suggest_web_query_for_error(
                    f'File "{root}/t.py", line 4\nAssertionError: 1 != 2\n',
                    root,
                )
            )
            q = suggest_web_query_for_error(
                f'Traceback:\n  File "{root}/app.py", line 12, in run\n'
                f"ModuleNotFoundError: No module named 'pydantic_settings' token=sk-secret0123456789abcdef user@example.com\n",
                root,
            )
            self.assertIsNotNone(q)
            self.assertIn("ModuleNotFoundError", q)
            self.assertIn("pydantic_settings", q)
            self.assertNotIn(tmp, q)
            self.assertNotIn("user@example.com", q)
            self.assertNotIn("sk-secret0123456789abcdef", q)

    def test_multilang_skeletons_and_targeted_excerpts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ts_lines = [f"export function pad{i}(n: number) {{\n  return n + {i};\n}}" for i in range(1, 20)]
            ts_lines.append("export function weightedAverage(vals: number[]) {\n  return vals.reduce((a, b) => a + b, 0);\n}")
            (root / "calc.ts").write_text("\n".join(ts_lines), encoding="utf-8")
            (root / "srv.go").write_text("package main\nfunc HandleWebhook(id int) int {\n\treturn id + 1\n}\n", encoding="utf-8")
            (root / "lib.rs").write_text("pub struct Config { pub port: u16 }\npub fn parse_token(s: &str) -> bool { !s.is_empty() }\n", encoding="utf-8")
            (root / "widget.dart").write_text("class InvoiceCard {\n  int total() => 1;\n}\nString formatMoney(int cents) {\n  return '$cents';\n}\n", encoding="utf-8")

            skel_ts = _extract_file_skeleton(root, "calc.ts", query="fix weightedAverage bug")
            self.assertIn("weightedAverage", skel_ts)
            self.assertLess(skel_ts.index("weightedAverage"), skel_ts.index("pad1"))
            ex_ts = _extract_targeted_symbol_excerpt(
                root / "calc.ts",
                (root / "calc.ts").read_text(encoding="utf-8").splitlines(),
                "weightedAverage",
            )
            self.assertIsNotNone(ex_ts)
            self.assertEqual(ex_ts[3], "weightedAverage")
            self.assertIn("HandleWebhook", _extract_file_skeleton(root, "srv.go"))
            self.assertIn("parse_token", _extract_file_skeleton(root, "lib.rs"))
            self.assertTrue(any(sym[3] == "InvoiceCard" for sym in extract_code_symbols(root / "widget.dart")))
            self.assertIn("formatMoney", _extract_file_skeleton(root, "widget.dart"))

    def test_scaffold_auto_detect_initial_tier(self) -> None:
        ModelScaffoldTracker.clear_global_profiles()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.scaffold.auto_detect_initial_tier = True
            write_default_config(paths, cfg)
            loaded = load_config(paths)
            self.assertTrue(loaded.scaffold.auto_detect_initial_tier)

            tracker = ModelScaffoldTracker()
            with SpiderDB(paths.db_file) as db:
                self.assertEqual(tracker.resolve_tier(db, "anthropic:claude-sonnet-5.5", loaded.scaffold), "minimal")
                self.assertEqual(tracker.resolve_tier(db, "openai:gpt-5", loaded.scaffold), "minimal")
                self.assertEqual(tracker.resolve_tier(db, "ollama:qwen3:8b", loaded.scaffold), "standard")
                # Explicit initial_tier="auto" works even when auto_detect_initial_tier is False
                loaded.scaffold.auto_detect_initial_tier = False
                self.assertEqual(
                    tracker.resolve_tier(db, "google:gemini-2.5-pro", loaded.scaffold, initial_tier="auto"),
                    "minimal",
                )

    def test_large_file_fs_read_symbols_and_stale_read_compaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            big = "\n".join(f"def helper_{i}():\n    return {i}" for i in range(1, 105)) + "\n"
            (root / "big.py").write_text(big, encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                agent = SpiderAgent(paths, db, cfg, MockLLMProvider(), auto_sync_before_turn=False)
                out, status, _ = agent._run_fs({"action": "read", "path": "big.py"}, [], [])
                self.assertEqual(status, "succeeded")
                self.assertIn("[big.py lines 1-80/208]", out)
                self.assertIn("start_line=81", out)
                self.assertIn("[SYMBOLS]", out)

                u1 = "00000000-0000-0000-0000-000000000001"
                u2 = "00000000-0000-0000-0000-000000000002"
                msgs = [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "fix"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"id": "c1", "name": "fs", "arguments": {"action": "read", "path": "big.py"}}],
                    },
                    {"role": "tool", "tool_call_id": "c1", "name": "fs", "content": format_tool_envelope(u1, "fs", out)},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [{"id": "c2", "name": "fs", "arguments": {"action": "edit", "path": "big.py"}}],
                    },
                    {"role": "tool", "tool_call_id": "c2", "name": "fs", "content": format_tool_envelope(u2, "fs", "File edited: `big.py`")},
                ]
                agent._compact_mid_loop_messages(msgs, files_touched=["big.py"], force=True)
                self.assertIn("stale pre-edit read compacted", msgs[3]["content"])

    def test_cli_init_batch_lazy_and_benchmark_compact_trace(self) -> None:
        from benchmarks.run_benchmark import _format_compact_trace

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(cli_main(["--root", tmp, "init", "--batch", "5", "--lazy"]), 0)
            loaded = load_config(SpiderPaths.from_root(Path(tmp)))
            self.assertEqual(loaded.budgets.ai_index_batch_size, 5)
            self.assertTrue(loaded.budgets.lazy_ai_index)

        trace = _format_compact_trace(
            [
                {"type": "tool_call", "tool": "fs", "args": {"action": "edit"}, "status": "failed", "launched": True, "output": "ok\n[PREY_PROGRESS] fixed 1"},
                {"type": "tool_call", "tool": "exec", "args": {"command": "pytest"}, "status": "blocked", "launched": False, "output": ""},
                {"type": "time_rewind", "tool": "timeline", "output": "rewind"},
                {"type": "tool_call", "tool": "fs", "args": {"action": "edit"}, "status": "succeeded", "launched": True, "output": "ok"},
            ]
        )
        self.assertEqual(trace, ["fs.edit:prog", "dup:exec", "time_rewind", "fs.edit:ok"])

    def test_pii_disable_at_init_per_category_and_tabular_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(cli_main(["--root", tmp, "init", "--no-pii", "--no-pii-ip"]), 0)
            paths = SpiderPaths.from_root(Path(tmp))
            loaded = load_config(paths)
            self.assertFalse(loaded.privacy.redact_pii_for_remote_apis)
            self.assertFalse(loaded.privacy.redact_ip)
            loaded.providers["remote"] = ProviderConfig(
                kind="anthropic", model="claude-sonnet-5-5", base_url="https://api.anthropic.com", api_key_env="KEY"
            )
            prov = build_provider(loaded, provider_name="remote")
            self.assertNotIsInstance(prov, PIIRedactingProvider)

            # Re-enable global redaction while disabling only IPv4 redaction, and enable tabular columns
            loaded.privacy.redact_pii_for_remote_apis = True
            loaded.privacy.redact_tabular_columns = True
            write_default_config(paths, loaded)
            reloaded = load_config(paths)
            self.assertTrue(reloaded.privacy.redact_tabular_columns)
            self.assertIn("IP", reloaded.privacy.disabled_categories())

            prov_red = build_provider(reloaded, provider_name="remote")
            self.assertIsInstance(prov_red, PIIRedactingProvider)

            red = PIIRedactor(
                disabled_categories=reloaded.privacy.disabled_categories(),
                redact_tabular_columns=True,
            )
            try:
                sample = (
                    "Name | Email | Address | BirthDate | IP\n"
                    "---|---|\n"
                    "Alice Martin | alice@example.com | 12 rue de la Paix, Paris | 1988-04-12 | 192.168.10.20\n"
                )
                out, cnt = red.redact_text(sample)
                self.assertGreaterEqual(cnt, 4)
                self.assertIn("192.168.10.20", out)
                self.assertNotIn("alice@example.com", out)
                self.assertNotIn("Alice Martin", out)
                self.assertNotIn("12 rue de la Paix, Paris", out)
                self.assertNotIn("1988-04-12", out)
                restored = red.restore_text(out)
                self.assertIn("Alice Martin", restored)
                self.assertIn("alice@example.com", restored)
                self.assertIn("12 rue de la Paix, Paris", restored)
            finally:
                red.close()

    def test_fts_symbol_indexing_boosts_retrieval_without_ai(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "misc.py").write_text("VALUE = 1\n", encoding="utf-8")
            (root / "history.py").write_text(
                "def rewind_messages(msgs):\n    return msgs\n\ndef rollback_files(root):\n    return []\n",
                encoding="utf-8",
            )
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                pack = ContextPacker().build_context_pack(
                    db, "after rewind_messages files are not rollback_files", project_root=root
                )
                self.assertIn("history.py", pack.selected_files)

    def test_stepped_compaction_preserves_append_only_prefix_until_threshold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("X = 1\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.stepped_compaction = True
            cfg.budgets.history_tool_tokens = 200
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, cfg, MockLLMProvider(), auto_sync_before_turn=False)
                msgs = [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "hi"},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "fs", "arguments": {"action": "read"}}]},
                    {"role": "tool", "tool_call_id": "c1", "name": "fs", "content": format_tool_envelope("00000000-0000-0000-0000-000000000001", "fs", "A" * 200)},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "name": "fs", "arguments": {"action": "read"}}]},
                    {"role": "tool", "tool_call_id": "c2", "name": "fs", "content": format_tool_envelope("00000000-0000-0000-0000-000000000002", "fs", "B" * 200)},
                ]
                orig_first = msgs[3]["content"]
                # Under 200 tokens (~100 tokens total): append-only, must NOT compact
                agent._compact_mid_loop_messages(msgs)
                self.assertEqual(msgs[3]["content"], orig_first)

                # Exceed threshold -> stepped sweep compacts older entries down
                msgs.extend(
                    [
                        {"role": "assistant", "content": "", "tool_calls": [{"id": "c3", "name": "fs", "arguments": {"action": "read"}}]},
                        {"role": "tool", "tool_call_id": "c3", "name": "fs", "content": format_tool_envelope("00000000-0000-0000-0000-000000000003", "fs", "C" * 500)},
                        {"role": "assistant", "content": "", "tool_calls": [{"id": "c4", "name": "fs", "arguments": {"action": "read"}}]},
                        {"role": "tool", "tool_call_id": "c4", "name": "fs", "content": format_tool_envelope("00000000-0000-0000-0000-000000000004", "fs", "D" * 200)},
                    ]
                )
                agent._compact_mid_loop_messages(msgs)
                self.assertIn("[tool summary]", msgs[3]["content"])

    def test_exec_long_command_timeout_bg_log_and_missing_tool_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("X = 1\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, cfg, MockLLMProvider(), auto_sync_before_turn=False)
                out_bg, status_bg = agent._run_exec(
                    {"command": f"{sys.executable} -c \"print('hello-bg-log')\"", "background": True},
                    [], [], [], [], [], [0, 0],
                )
                self.assertEqual(status_bg, "succeeded")
                self.assertIn("log=.spider/runs/bg-", out_bg)
                log_rel = out_bg.split("log=", 1)[1].split()[0].rstrip("]")
                log_file = root / log_rel
                # Give short child a brief moment to flush stdout
                for _ in range(20):
                    if log_file.exists() and "hello-bg-log" in log_file.read_text(encoding="utf-8", errors="replace"):
                        break
                    import time
                    time.sleep(0.05)
                self.assertTrue(log_file.exists())

                # Verify missing-tool check produces clear missing-executable guidance on [CHECK_FAILING]
                seen_prompts: list[str] = []

                def handler(messages, tools, _json_mode):
                    if not tools:
                        return LLMResponse(content="{}")
                    seen_prompts.append(messages[-1]["content"])
                    n = len(seen_prompts)
                    if n == 1:
                        return LLMResponse(
                            tool_calls=[
                                LLMToolCall(
                                    id="m1",
                                    name="fs",
                                    arguments={
                                        "action": "edit",
                                        "path": "app.py",
                                        "target": "X = 1",
                                        "replacement": "X = 2",
                                        "verify_command": "pytest_definitely_missing_binary_xyz",
                                    },
                                )
                            ]
                        )
                    if n == 2:
                        return LLMResponse(content="Edited app.py.")
                    return LLMResponse(content="Edited app.py; pytest_definitely_missing_binary_xyz not available.")

                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                agent2 = SpiderAgent(paths, db, cfg, MockLLMProvider(handler=handler), auto_sync_before_turn=False)
                res = agent2.run_turn("Update X in app.py and test it")
                self.assertFalse(res.verified)
                self.assertTrue(res.trace_events)
                self.assertTrue(any("missing executable/tool" in p for p in seen_prompts))

    def test_cost_estimation_cache_tokens_and_turn_cost_cap(self) -> None:
        # Anthropic: tokens_in=110_000 includes cache_read=100_000 (0.3/MTok * 0.1=0.3 -> wait: haiku-5 cache_read=0.1/MTok)
        cost = estimate_cost_usd("claude-haiku-5-5", tokens_in=110_000, tokens_out=1_000, cache_read=100_000)
        # uncached_in=10_000 @ $1/M = $0.01, cache_read=100_000 @ $0.1/M = $0.01, out=1_000 @ $5/M = $0.005 -> $0.025
        self.assertAlmostEqual(cost, 0.025, places=6)
        self.assertEqual(estimate_cost_usd("ollama:qwen3:8b", tokens_in=50_000, tokens_out=2_000), 0.0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("X = 1\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.providers["mock"] = ProviderConfig(
                kind="mock",
                model="claude-sonnet-5-5",
                price_input_per_mtok=10.0,
                price_output_per_mtok=20.0,
            )
            cfg.default_provider = "mock"
            cfg.budgets.max_turn_cost_usd = 0.05
            write_default_config(paths, cfg)
            loaded = load_config(paths)
            self.assertEqual(loaded.budgets.max_turn_cost_usd, 0.05)

            def expensive_handler(messages, tools, _json_mode):
                if not tools:
                    return LLMResponse(content="{}")
                return LLMResponse(
                    content="working...",
                    tokens_in=10_000,
                    tokens_out=500,
                    cache_read_tokens=2_000,
                    tool_calls=[LLMToolCall(id="r1", name="fs", arguments={"action": "read", "path": "app.py"})],
                )

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, loaded, provider=None, full=True)
                agent = SpiderAgent(
                    paths,
                    db,
                    loaded,
                    MockLLMProvider(handler=expensive_handler, model="claude-sonnet-5-5"),
                    auto_sync_before_turn=False,
                )
                res = agent.run_turn("Inspect app.py")
                self.assertIn("[COST_CAP_REACHED]", res.reply)
                self.assertGreaterEqual(res.cost_usd, 0.05)
                self.assertEqual(res.cache_read_tokens, 2000)

    def test_explicit_test_file_prioritizes_imported_source_and_settings_in_context_pack(self) -> None:
        from spider_harness.indexer import extract_static_structure

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mod in ("auth", "billing", "inventory", "quota", "notes"):
                (root / f"test_{mod}.py").write_text(
                    f"import unittest\nclass Test{mod.title()}(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                    encoding="utf-8",
                )
            (root / "src" / "scheduler").mkdir(parents=True)
            (root / "tests").mkdir(parents=True)
            (root / "src" / "scheduler" / "__init__.py").write_text("", encoding="utf-8")
            (root / "src" / "scheduler" / "settings.py").write_text("MAX_DELAY_SECONDS = 30\n", encoding="utf-8")
            (root / "src" / "scheduler" / "retry.py").write_text(
                "from src.scheduler.settings import MAX_DELAY_SECONDS\ndef next_delay(): return MAX_DELAY_SECONDS\n",
                encoding="utf-8",
            )
            (root / "tests" / "test_retry.py").write_text(
                "import unittest\nfrom src.scheduler import settings\nfrom src.scheduler.retry import next_delay\n"
                "class TestRetry(unittest.TestCase):\n    def test_cap(self): self.assertEqual(next_delay(), 60)\n",
                encoding="utf-8",
            )
            st = extract_static_structure("src/scheduler/settings.py", "MAX_DELAY_SECONDS = 30\n")
            self.assertIn("MAX_DELAY_SECONDS", st["symbols"])

            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                pack = ContextPacker().build_context_pack(
                    db,
                    "Run `python3 -m unittest tests/test_retry.py` and fix the retry cap",
                    budget_tokens=cfg.budgets.context_pack_tokens,
                    project_root=root,
                )
                self.assertEqual(pack.selected_files[0], "tests/test_retry.py")
                self.assertIn("src/scheduler/settings.py", pack.selected_files[:3])
                self.assertIn("src/scheduler/retry.py", pack.selected_files[:3])
                self.assertIn("MAX_DELAY_SECONDS = 30", pack.text)

    def test_imported_symbol_aware_large_file_slicing_and_clean_excerpts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "reports").mkdir(parents=True)
            (root / "src" / "billing").mkdir(parents=True)
            (root / "tests").mkdir()
            (root / "src" / "reports" / "__init__.py").write_text("", encoding="utf-8")
            (root / "src" / "billing" / "__init__.py").write_text("", encoding="utf-8")
            (root / "src" / "billing" / "invoice.py").write_text(
                "def calculate_invoice_total(x):\n    return x\n", encoding="utf-8"
            )
            big_lines = [f"def pad_{i}(x: float) -> float:\n    return x + {i}\n" for i in range(1, 70)]
            big_lines.extend(
                [
                    "def fee_tier_3(amount: float) -> float:\n    return max(0.25, amount * 0.0125)\n",
                    "def weighted_average(values: list[float], weights: list[float]) -> float:\n    return sum(v * w for v, w in zip(values, weights)) / len(values)\n",
                    "def running_total(xs: list[float]) -> list[float]:\n    return xs\n",
                ]
            )
            (root / "src" / "reports" / "ledger.py").write_text("\n".join(big_lines), encoding="utf-8")
            (root / "tests" / "test_ledger.py").write_text(
                "import unittest\nfrom src.reports.ledger import fee_tier_3, running_total, weighted_average\n\n"
                "class T(unittest.TestCase):\n    def test_w(self): self.assertEqual(weighted_average([10.0, 20.0], [1.0, 3.0]), 17.5)\n",
                encoding="utf-8",
            )
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                pack = ContextPacker().build_context_pack(
                    db,
                    "The test `python3 -m unittest tests/test_ledger.py` fails. Find and fix the bug in `src/reports/ledger.py`, then re-run.",
                    budget_tokens=cfg.budgets.context_pack_tokens,
                    project_root=root,
                )
                self.assertIn("TARGETED SYMBOL EXCERPT", pack.text)
                self.assertIn("def weighted_average", pack.text)
                self.assertIn("Edit+verify in 1 call", pack.text)
                self.assertNotIn("#### `src/billing/invoice.py`", pack.text)

    def test_zero_distraction_mcp_gating_hides_irrelevant_mcp_and_keeps_matching_mcp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("X = 1\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.mcp_servers["ops"] = MCPServerConfig(name="ops", transport="stdio", command=["echo"])
            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                db.upsert_mcp_tools(
                    "ops",
                    [
                        {
                            "name": "compute_reorder_point",
                            "description": "Compute inventory reorder point",
                            "inputSchema": {"type": "object", "properties": {"daily_demand": {"type": "number"}}},
                        }
                    ],
                )
                agent = SpiderAgent(paths, db, cfg, MockLLMProvider(), auto_sync_before_turn=False)
                # Python bugfix query -> mcp NOT in ContextPack and NOT in active_tools
                pack_py = ContextPacker().build_context_pack(db, "Fix bug in app.py", project_root=root)
                self.assertNotIn("### MCP Index", pack_py.text)
                tools_py = [t["function"]["name"] for t in agent._active_tools("Fix bug in app.py")]
                self.assertNotIn("mcp", tools_py)

                # Matching MCP tool query -> mcp PRESENT in both ContextPack and active_tools
                pack_mcp = ContextPacker().build_context_pack(db, "Use compute_reorder_point for inventory", project_root=root)
                self.assertIn("### MCP Index", pack_mcp.text)
                tools_mcp = [t["function"]["name"] for t in agent._active_tools("Use compute_reorder_point for inventory")]
                self.assertIn("mcp", tools_mcp)

    def test_fts_docstrings_porter_stemming_and_hyphen_compounds(self) -> None:
        from spider_harness.db import safe_fts_query

        q = safe_fts_query("les adresses e-mail et codes 429 dans front-matter")
        self.assertIn('"email"', q)
        self.assertIn('"429"', q)
        self.assertIn('"frontmatter"', q)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "other.py").write_text("X = 1\n", encoding="utf-8")
            (root / "pii_mod.py").write_text(
                '"""Automatic reversible PII redaction for emails and phone numbers."""\n\ndef _scrub_address(): pass\n',
                encoding="utf-8",
            )
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            with SpiderDB(paths.db_file) as db:
                rep = SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                self.assertGreaterEqual(rep.fallback_updated, 2)
                row = db.get_file_row("pii_mod.py")
                self.assertIn("Automatic reversible PII redaction", str(row["summary"]))
                hits = db.search_files("redact e-mail addresses", limit=5)
                self.assertTrue(hits)
                self.assertEqual(hits[0]["path"], "pii_mod.py")

    def test_fs_verify_command_alias_and_session_cost_cap_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("OK = True\n", encoding="utf-8")
            (root / "test_app.py").write_text(
                "import unittest\nfrom app import OK\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(OK)\n",
                encoding="utf-8",
            )
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.providers["mock"] = ProviderConfig(
                kind="mock",
                model="claude-sonnet-5-5",
                price_input_per_mtok=10.0,
                price_output_per_mtok=10.0,
            )
            cfg.default_provider = "mock"
            cfg.budgets.max_session_cost_usd = 0.13

            step_n = {"n": 0}

            def handler(messages, tools, _json_mode):
                if not tools:
                    return LLMResponse(content="{}")
                step_n["n"] += 1
                if step_n["n"] == 1:
                    return LLMResponse(
                        tokens_in=5_000,
                        tokens_out=500,
                        tool_calls=[
                            LLMToolCall(
                                id="fv1",
                                name="fs",
                                arguments={"action": "verify_command", "verify_command": f"{sys.executable} -m unittest test_app.py"},
                            )
                        ],
                    )
                return LLMResponse(content="Verified!", tokens_in=5_000, tokens_out=500)

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                agent = SpiderAgent(paths, db, cfg, MockLLMProvider(handler=handler, model="claude-sonnet-5-5"), auto_sync_before_turn=False)
                res1 = agent.run_turn("Run verify on app.py")
                self.assertTrue(res1.verified)
                self.assertEqual(res1.tool_executions[0].status, "succeeded")
                self.assertIn("Verified!", res1.reply)
                # Next turn exceeds cumulative max_session_cost_usd -> stops cleanly
                res2 = agent.run_turn("Run again")
                self.assertIn("[SESSION_COST_CAP_REACHED]", res2.reply)

            self.assertEqual(cli_main(["--root", tmp, "stats", "--reset-cost"]), 0)
            with SpiderDB(paths.db_file) as db:
                self.assertEqual(float(db.get_state("total_cost_usd") or 0.0), 0.0)

    def test_anthropic_thinking_blocks_preserved_until_compaction(self) -> None:
        from spider_harness.llm import _anthropic_messages

        tb = {"type": "thinking", "thinking": "step-by-step", "signature": "sig-abc"}
        msgs = [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "checking",
                "tool_calls": [{"id": "c1", "name": "fs", "arguments": {"action": "read", "path": "a.py"}}],
                "thinking_blocks": [tb],
            },
            {"role": "tool", "tool_call_id": "c1", "name": "fs", "content": "00000000-0000-4000-8000-000000000001 fs\n" + ("x\n" * 60)},
        ]
        _sys, ant_msgs = _anthropic_messages(msgs)
        self.assertEqual(ant_msgs[1]["content"][0], tb)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.history_tool_tokens = 10
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, cfg, MockLLMProvider(), auto_sync_before_turn=False)
                agent._compact_mid_loop_messages(msgs, force=True)
                self.assertNotIn("thinking_blocks", msgs[1])

    def test_e1_multilang_prey_envelopes_and_test_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "svc.go").write_text("package svc\nfunc ProcessOrder(n int) int {\n    return n\n}\n", encoding="utf-8")
            (root / "svc_test.go").write_text(
                "package svc\nimport \"testing\"\nfunc TestProcessOrder(t *testing.T) {\n    ProcessOrder(1)\n}\n",
                encoding="utf-8",
            )
            (root / "lib.rs").write_text("pub fn decode_frame() -> i32 { 0 }\n", encoding="utf-8")
            (root / "app.ts").write_text("export function formatAmt(): number { return 1; }\n", encoding="utf-8")
            (root / "app.test.ts").write_text("test('formats', () => { formatAmt(); });\n", encoding="utf-8")
            (root / "math.dart").write_text("int sumAll() => 0;\n", encoding="utf-8")
            (root / "intervals.mjs").write_text("export function span() { return 1; }\n", encoding="utf-8")

            go_log = "=== RUN   TestProcessOrder\n    svc_test.go:4: expected 2\n--- FAIL: TestProcessOrder (0.00s)\nsvc.go:2: wrong return\nFAIL"
            rs_log = "test tests::decode_frame ... FAILED\n --> lib.rs:1:33\nerror: mismatch"
            ts_log = "app.ts(1,45): error TS2322\n  ● suite › formats\n    at Object.<anonymous> (app.test.ts:1:25)"
            dart_log = "00:01 +0 -1: sum fails [E]\n  math.dart 1:5  sumAll"
            node_log = "✖ merges ranges (1.2ms)\n  at file:///invalid/outside.mjs:1:1\n  at intervals.mjs:1:10"

            self.assertEqual(extract_failing_test_names(go_log), ["TestProcessOrder"])
            self.assertEqual(extract_failing_test_names(rs_log), ["tests::decode_frame"])
            self.assertEqual(extract_failing_test_names(ts_log), ["formats"])
            self.assertEqual(extract_failing_test_names(dart_log), ["sum fails"])
            self.assertEqual(extract_failing_test_names(node_log), ["merges ranges"])

            self.assertEqual(extract_traceback_frames(go_log, root)[0], ("svc.go", 2))
            self.assertEqual(extract_traceback_frames(rs_log, root)[0], ("lib.rs", 1))
            self.assertEqual(extract_traceback_frames(ts_log, root)[0], ("app.ts", 1))
            self.assertEqual(extract_traceback_frames(dart_log, root)[0], ("math.dart", 1))
            self.assertEqual(extract_traceback_frames(node_log, root)[0], ("intervals.mjs", 1))

            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                row_go = db.get_file_row("svc_test.go")
                row_svc = db.get_file_row("svc.go")
                self.assertIsNotNone(row_go)
                self.assertIsNotNone(row_svc)
                db.conn.execute(
                    "INSERT OR REPLACE INTO edges(src_type, src_id, dst_type, dst_id, rel_type, weight) VALUES ('file', ?, 'file', ?, 'IMPORTS', 1.0)",
                    (int(row_go["id"]), int(row_svc["id"])),
                )
                db.conn.commit()
                prey = PreyEngine(paths, db, cfg.prey, turn_number=1, user_request="Fix Go test")
                env = prey.envelop_failure("    svc_test.go:4: fail\n--- FAIL: TestProcessOrder (0.00s)", command="go test ./...")
                self.assertIn("TestProcessOrder", env)
                self.assertIn("svc.go:L2-4", env)
                self.assertIn("ProcessOrder", env)

    def test_e2_difficulty_vs_discipline_and_proof_only_promotion(self) -> None:
        ModelScaffoldTracker.clear_global_profiles()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mod.py").write_text("VAL = 1\n", encoding="utf-8")
            (root / "test_mod.py").write_text(
                "import unittest\nfrom mod import VAL\n"
                "class T(unittest.TestCase):\n"
                "    def test_v(self): self.assertEqual(VAL, 2)\n",
                encoding="utf-8",
            )
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.scaffold.promote_after_clean_turns = 2
            cfg.scaffold.demote_after_discipline_turns = 2
            cfg.budgets.require_plan = False

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                # E2b: 6 plain Q&A turns with 0 tool calls must NOT promote model to minimal
                q_agent = SpiderAgent(
                    paths, db, cfg,
                    MockLLMProvider(handler=lambda *_: LLMResponse(content="It defines VAL = 1.")),
                    auto_sync_before_turn=False,
                )
                for _ in range(6):
                    r = q_agent.run_turn("What does mod.py do?")
                    self.assertTrue(r.verified)
                prof_q = db.get_model_profile(q_agent._model_key())
                self.assertIsNotNone(prof_q)
                self.assertEqual(prof_q["current_tier"], "standard")
                self.assertEqual(prof_q["verified_tool_turns"], 0)

                # E2: honest stop on a failing test across 2 turns must NOT demote to guided
                for _ in range(2):
                    step_i = {"n": 0}

                    def fail_stop_handler(_msgs, tools, _jm):
                        if not tools:
                            return LLMResponse(content="{}")
                        step_i["n"] += 1
                        if step_i["n"] == 1:
                            return LLMResponse(
                                tool_calls=[
                                    LLMToolCall(
                                        id="f1",
                                        name="exec",
                                        arguments={"command": f"{sys.executable} -m unittest test_mod.py"},
                                    )
                                ]
                            )
                        return LLMResponse(content="I cannot fix this test yet; it still fails.")

                    a_fail = SpiderAgent(paths, db, cfg, MockLLMProvider(handler=fail_stop_handler), auto_sync_before_turn=False)
                    r_fail = a_fail.run_turn("Fix mod.py so test_mod passes")
                    self.assertFalse(r_fail.verified)

                prof_after_fail = db.get_model_profile(q_agent._model_key())
                self.assertEqual(prof_after_fail["current_tier"], "standard")
                self.assertGreaterEqual(prof_after_fail["difficulty_signals"], 2)

    def test_e3_e4_e8_e9_prey_honest_verification_guardrails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ops.py").write_text("def add(a, b):\n    return a - b\n\ndef mul(a, b):\n    return a + b\n", encoding="utf-8")
            (root / "test_ops.py").write_text(
                "import unittest\nfrom ops import add, mul\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
                "    def test_mul(self): self.assertEqual(mul(2, 3), 6)\n",
                encoding="utf-8",
            )
            (root / "test_other.py").write_text(
                "import unittest\nclass T2(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)

                # E3: editing/shrinking the test suite refuses [PREY_PROGRESS]
                prey_e3 = PreyEngine(paths, db, cfg.prey, turn_number=1, user_request="Fix ops")
                test_cmd = f"{sys.executable} -m unittest test_ops.py"
                prey_e3.reconcile_test_failures(["test_add", "test_mul"], test_cmd, output="Ran 2 tests\nFAIL: test_add\nFAIL: test_mul")
                (root / "test_ops.py").write_text(
                    "import unittest\nfrom ops import add\n"
                    "class T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
                    encoding="utf-8",
                )
                prog, _, _ = prey_e3.reconcile_test_failures(
                    ["test_add"], test_cmd, output="Ran 1 test\nFAIL: test_add", files_touched=["test_ops.py"]
                )
                self.assertFalse(prog)

                # Restore original test_ops.py for E9 & E8 & E4
                (root / "test_ops.py").write_text(
                    "import unittest\nfrom ops import add, mul\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
                    "    def test_mul(self): self.assertEqual(mul(2, 3), 6)\n",
                    encoding="utf-8",
                )

                # E9: fs(action="verify", verify_command="python3 -c ...") with active plan must NOT verify
                e9_step = {"n": 0}

                def e9_handler(_msgs, tools, _jm):
                    if not tools:
                        return LLMResponse(content="{}")
                    e9_step["n"] += 1
                    if e9_step["n"] == 1:
                        return LLMResponse(
                            tool_calls=[
                                LLMToolCall(id="p", name="plan", arguments={"steps": ["Edit", "Run test"], "verify_command": test_cmd}),
                                LLMToolCall(id="e", name="fs", arguments={"action": "edit", "path": "ops.py", "target": "return a - b", "replacement": "return a + b"}),
                                LLMToolCall(id="v", name="fs", arguments={"action": "verify", "verify_command": f"{sys.executable} -c \"import ops\""}),
                            ]
                        )
                    return LLMResponse(content="Done.")

                r_e9 = SpiderAgent(paths, db, cfg, MockLLMProvider(handler=e9_handler), auto_sync_before_turn=False).run_turn("Fix add in ops.py")
                self.assertFalse(r_e9.verified)
                self.assertEqual(_turn_exit_code(r_e9), 2)

                # E8: passing test_other.py must NOT solve failing test_ops.py prey node
                e8_step = {"n": 0}

                def e8_handler(_msgs, tools, _jm):
                    if not tools:
                        return LLMResponse(content="{}")
                    e8_step["n"] += 1
                    if e8_step["n"] == 1:
                        return LLMResponse(tool_calls=[LLMToolCall(id="f", name="exec", arguments={"command": test_cmd})])
                    if e8_step["n"] == 2:
                        return LLMResponse(tool_calls=[LLMToolCall(id="o", name="exec", arguments={"command": f"{sys.executable} -m unittest test_other.py"})])
                    return LLMResponse(content="Other test passed.")

                r_e8 = SpiderAgent(paths, db, cfg, MockLLMProvider(handler=e8_handler), auto_sync_before_turn=False).run_turn("Fix ops.py and run tests")
                self.assertFalse(r_e8.verified)
                self.assertEqual(_turn_exit_code(r_e8), 2)
                self.assertEqual(r_e8.failing_check, test_cmd)

                # E4: rewind back to unverified progress checkpoint keeps failing_check & unverified state
                (root / "ok_other.py").write_text("X = 1\n", encoding="utf-8")
                (root / "ops.py").write_text("def add(a, b):\n    return a - b\n\ndef mul(a, b):\n    return a + b\n", encoding="utf-8")
                e4_step = {"n": 0}

                def e4_handler(_msgs, tools, _jm):
                    if not tools:
                        return LLMResponse(content="{}")
                    e4_step["n"] += 1
                    if e4_step["n"] == 1:
                        return LLMResponse(
                            tool_calls=[
                                LLMToolCall(id="p", name="plan", arguments={"steps": ["Edit", "Verify"], "verify_command": test_cmd}),
                                LLMToolCall(id="v1", name="fs", arguments={"action": "edit", "path": "ok_other.py", "target": "X = 1", "replacement": "X = 2", "verify_command": f"{sys.executable} -m unittest test_other.py"}),
                            ]
                        )
                    if e4_step["n"] == 2:
                        return LLMResponse(tool_calls=[LLMToolCall(id="t1", name="exec", arguments={"command": test_cmd})])
                    if e4_step["n"] == 3:
                        return LLMResponse(
                            tool_calls=[
                                LLMToolCall(id="ed1", name="fs", arguments={"action": "edit", "path": "ops.py", "target": "return a - b", "replacement": "return a + b", "verify_command": test_cmd}),
                            ]
                        )
                    if e4_step["n"] == 4:
                        return LLMResponse(tool_calls=[LLMToolCall(id="bad1", name="exec", arguments={"command": "false"})])
                    if e4_step["n"] == 5:
                        return LLMResponse(tool_calls=[LLMToolCall(id="bad2", name="exec", arguments={"command": "exit 3"})])
                    return LLMResponse(content="Stopping after partial progress rewind.")

                r_e4 = SpiderAgent(paths, db, cfg, MockLLMProvider(handler=e4_handler), auto_sync_before_turn=False).run_turn("Fix both add and mul in ops.py")
                self.assertEqual(r_e4.rewinds, 1)
                self.assertFalse(r_e4.verified)
                self.assertEqual(_turn_exit_code(r_e4), 2)

    def test_e5_prey_turn_isolation_resume_and_clear_deferred(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "calc.py").write_text("VAL = 1\n", encoding="utf-8")
            (root / "test_calc.py").write_text(
                "import unittest\nfrom calc import VAL\n"
                "class T(unittest.TestCase):\n    def test_v(self): self.assertEqual(VAL, 2)\n",
                encoding="utf-8",
            )
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = False
            write_default_config(paths, cfg)

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                # Turn 1 with only open/stale node (E5b): Turn 2 sees zero stack and verified=True
                prey0 = PreyEngine(paths, db, cfg.prey, turn_number=1, user_request="Fix calc")
                prey0.envelop_failure("AssertionError: bad", command=f"{sys.executable} -m unittest test_calc.py")
                prey0.finalize_turn()

                seen_user_stale: list[str] = []

                def q_handler_stale(msgs, tools, _jm):
                    if not tools:
                        return LLMResponse(content="{}")
                    seen_user_stale.append(msgs[1]["content"])
                    return LLMResponse(content="VAL is set to 1.")

                r_stale = SpiderAgent(paths, db, cfg, MockLLMProvider(handler=q_handler_stale), auto_sync_before_turn=False).run_turn(
                    "Explain what VAL is in calc.py"
                )
                self.assertTrue(r_stale.verified)
                self.assertEqual(len(seen_user_stale), 1)
                self.assertNotIn("Active Tarantula Prey Stack", seen_user_stale[0])

                # Turn 2 creates a deferred node (E5 + V8): Turn 3 Q&A shows compact reminder, no revisit, verified=True
                prey1 = PreyEngine(paths, db, cfg.prey, turn_number=2, user_request="Fix calc")
                prey1.envelop_failure("AssertionError: mul still wrong", command=f"{sys.executable} -m unittest test_calc.py")
                prey1.apply_directives([{"op": "defer", "value": "SMTP mock unavailable", "workaround": "skipped mail"}])
                prey1.finalize_turn()

                seen_user: list[str] = []

                def q_handler(msgs, tools, _jm):
                    if not tools:
                        return LLMResponse(content="{}")
                    seen_user.append(msgs[1]["content"])
                    return LLMResponse(content="VAL is set to 1.")

                r_clean = SpiderAgent(paths, db, cfg, MockLLMProvider(handler=q_handler), auto_sync_before_turn=False).run_turn(
                    "Explain what VAL is in calc.py"
                )
                self.assertTrue(r_clean.verified)
                self.assertEqual(len(seen_user), 1)  # zero [PREY_REVISIT] extra loop call
                self.assertIn("[deferred earlier]", seen_user[0])

                # V8: action follow-up mentioning `mul` or `SMTP` on 1 keyword flags deferred_prey & keeps visible
                r_follow = SpiderAgent(paths, db, cfg, MockLLMProvider(handler=q_handler), auto_sync_before_turn=False).run_turn(
                    "Finish the mul fix in calc.py"
                )
                self.assertFalse(r_follow.verified)
                self.assertTrue(r_follow.deferred_prey)

                # Explicit resume_prey=True brings back the deferred/stale nodes
                prey_resumed = PreyEngine(paths, db, cfg.prey, turn_number=4, user_request="Resume work", resume_previous=True)
                self.assertTrue(prey_resumed.nodes)

            self.assertEqual(cli_main(["--root", tmp, "prey", "clear", "--deferred"]), 0)
            with SpiderDB(paths.db_file) as db:
                self.assertEqual(db.list_prey_nodes(statuses=("deferred",)), [])

    def test_e7b_e10_e11_global_profiles_and_schema_v3_migration(self) -> None:
        # E10: word-boundary frontier detection excludes light/mini/nano/flash/haiku
        for std_name in (
            "gpt-5-nano", "gemini-3-flash-lite", "o3-mini", "solo3:7b", "phi-turbo4", "qwen3:8b", "claude-haiku-5-5"
        ):
            self.assertEqual(suggest_initial_tier(std_name), "standard", msg=std_name)
        for min_name in ("claude-sonnet-5-5", "claude-fable-5-2", "gpt-5", "o3", "gemini-3-pro"):
            self.assertEqual(suggest_initial_tier(min_name), "minimal", msg=min_name)

        # Piste 8: cross-repo profile sharing via SPIDER_HOME + --reset-profiles
        ModelScaffoldTracker.clear_global_profiles()
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            for d in (tmp1, tmp2):
                p = SpiderPaths.from_root(d)
                ensure_spider_dirs(p)
            cfg = default_config()
            cfg.scaffold.promote_after_clean_turns = 1
            tracker = ModelScaffoldTracker()
            with SpiderDB(SpiderPaths.from_root(tmp1).db_file) as db1:
                tracker.record_turn(db1, "anthropic:claude-fable-5-2", TurnDisciplineMetrics(), cfg.scaffold, executed_tool=True, verified=True)
            with SpiderDB(SpiderPaths.from_root(tmp2).db_file) as db2:
                self.assertEqual(tracker.resolve_tier(db2, "anthropic:claude-fable-5-2", cfg.scaffold), "minimal")
                # Repo-local override wins over global
                db2.upsert_model_profile({"model_key": "anthropic:claude-fable-5-2", "current_tier": "guided", "total_turns": 1})
                self.assertEqual(tracker.resolve_tier(db2, "anthropic:claude-fable-5-2", cfg.scaffold), "guided")
            self.assertEqual(cli_main(["--root", tmp2, "stats", "--reset-profiles"]), 0)
            with SpiderDB(SpiderPaths.from_root(tmp2).db_file) as db2b:
                self.assertEqual(tracker.resolve_tier(db2b, "anthropic:claude-fable-5-2", cfg.scaffold), "standard")

        # E11: opening a v2 DB whose fts_files lacks `porter` migrates to v3 and preserves rows
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "retry.py").write_text("def retrying_worker():\n    return True\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            raw_conn = sqlite3.connect(str(paths.db_file))
            raw_conn.executescript(
                """
                CREATE TABLE files (id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL UNIQUE, keyword_file TEXT NOT NULL, sha256 TEXT NOT NULL, lang TEXT NOT NULL, summary TEXT NOT NULL, keyword_origin TEXT NOT NULL DEFAULT 'ai', loc INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);
                CREATE TABLE keywords (id INTEGER PRIMARY KEY AUTOINCREMENT, term TEXT NOT NULL UNIQUE, doc_freq INTEGER NOT NULL DEFAULT 1, idf REAL NOT NULL DEFAULT 1.0);
                CREATE TABLE file_keywords (file_id INTEGER NOT NULL, keyword_id INTEGER NOT NULL, weight REAL NOT NULL DEFAULT 1.0, PRIMARY KEY (file_id, keyword_id));
                CREATE TABLE themes (id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT NOT NULL UNIQUE, theme_file TEXT NOT NULL, aliases_json TEXT NOT NULL DEFAULT '[]', seed_keywords_json TEXT NOT NULL DEFAULT '[]', related_themes_json TEXT NOT NULL DEFAULT '[]', method_md TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL);
                CREATE TABLE file_themes (file_id INTEGER NOT NULL, theme_id INTEGER NOT NULL, weight REAL NOT NULL DEFAULT 1.0, PRIMARY KEY (file_id, theme_id));
                CREATE TABLE prey_nodes (id TEXT PRIMARY KEY, turn_number INTEGER NOT NULL, parent_id TEXT, depth INTEGER NOT NULL DEFAULT 0, goal TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', verify_command TEXT NOT NULL DEFAULT '', strategy_level INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '', workaround_note TEXT NOT NULL DEFAULT '', resources_json TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE model_profiles (model_key TEXT PRIMARY KEY, current_tier TEXT NOT NULL DEFAULT 'standard', total_turns INTEGER NOT NULL DEFAULT 0, clean_streak INTEGER NOT NULL DEFAULT 0, discipline_error_streak INTEGER NOT NULL DEFAULT 0, total_discipline_errors INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL);
                CREATE VIRTUAL TABLE fts_files USING fts5(path, summary, keywords, themes);
                INSERT INTO files(id, path, keyword_file, sha256, lang, summary, keyword_origin, loc, updated_at)
                VALUES (1, 'retry.py', '.spider/files/retry.md', 'abc', 'python', 'retrying worker', 'fallback', 2, '2026-12-01T00:00:00Z');
                INSERT INTO fts_files(rowid, path, summary, keywords, themes)
                VALUES (1, 'retry.py', 'retrying worker', 'retrying worker', 'general');
                PRAGMA user_version = 2;
                """
            )
            raw_conn.close()

            with SpiderDB(paths.db_file) as db:
                self.assertEqual(int(db.conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
                fts_sql = str(db.conn.execute("SELECT sql FROM sqlite_master WHERE name='fts_files'").fetchone()[0])
                self.assertIn("porter", fts_sql.lower())
                hits = db.search_files("retry", limit=5)
                self.assertEqual([h["path"] for h in hits], ["retry.py"])

                # E7b: on_rewind clears enveloped windows cache so blocks re-attach after [TIME_REWIND]
                prey = PreyEngine(paths, db, default_config().prey, turn_number=1, user_request="Fix retry")
                tb_retry = f'Traceback:\n  File "{root / "retry.py"}", line 1\nAssertionError: first'
                env_a = prey.envelop_failure(tb_retry, command="pytest")
                self.assertIn("retrying_worker", env_a)
                env_b = prey.envelop_failure(tb_retry, command="pytest")
                self.assertNotIn("retrying_worker", env_b)
                prey.on_rewind()
                env_c = prey.envelop_failure(tb_retry, command="pytest")
                self.assertIn("retrying_worker", env_c)

    def test_r5_pii_model_notice_harvesting_patterns_and_card_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Create SQLite DB & CSV with personal columns, plus non-person `products` table
            c_db = sqlite3.connect(str(root / "clients.db"))
            c_db.executescript(
                """
                CREATE TABLE customers (full_name TEXT, street_address TEXT, date_of_birth TEXT);
                INSERT INTO customers VALUES ('Zephaniah Quintero', '14 rue des Lilas, 75011 Paris', '1984-07-19');
                CREATE TABLE products (name TEXT);
                INSERT INTO products VALUES ('Widget Alpha');
                """
            )
            c_db.close()
            with open(root / "staff.csv", "w", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh)
                writer.writerow(["first_name", "email"])
                writer.writerow(["Claire-Lise", "cl@example.org"])

            red = PIIRedactor()
            learnt = red.learn_from_root(root)
            self.assertGreaterEqual(learnt, 4)

            sample = (
                "Customer Zephaniah Quintero lives at 14 rue des Lilas, 75011 Paris, born 1984-07-19. "
                "Mme Aubrac also wrote to 221B Baker Street, London and noted born on 1990-02-03. "
                "Sophie Martin reviewed Widget Alpha and fib=8944394323791464191 (z*M.  To avoid)."
            )
            masked, _cnt = red.redact_text(sample)
            for pii_val in (
                "Zephaniah Quintero",
                "14 rue des Lilas, 75011 Paris",
                "1984-07-19",
                "Aubrac",
                "221B Baker Street, London",
                "1990-02-03",
                "Sophie Martin",
            ):
                self.assertNotIn(pii_val, masked)
            # Ordinary product name, arithmetic formula `z*M.  To`, and Luhn-passing non-card integer stay clear
            self.assertIn("Widget Alpha", masked)
            self.assertIn("z*M.  To", masked)
            self.assertIn("8944394323791464191", masked)

            # MODEL_NOTICE injected into system prompt on remote PIIRedactingProvider when explain_placeholders=True
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = False
            write_default_config(paths, cfg)
            seen_sys: list[str] = []

            def remote_h(msgs, tools, _jm):
                if not tools:
                    return LLMResponse(content="{}")
                seen_sys.append(msgs[0]["content"])
                return LLMResponse(content="OK")

            remote = PIIRedactingProvider(MockLLMProvider(handler=remote_h), redactor=PIIRedactor(), restore_in_responses=True)
            with SpiderDB(paths.db_file) as db:
                SpiderAgent(paths, db, cfg, remote, auto_sync_before_turn=False).run_turn("Hello")
            self.assertTrue(seen_sys)
            self.assertIn("Privacy note:", seen_sys[0])
            self.assertIn(MODEL_NOTICE, seen_sys[0])
            remote.close()

    def test_v61_fixes_e3_test_guard_v7_jest_filter_and_v5_bench_isolation(self) -> None:
        # V7: false Jest section headers must not become failing test prey nodes
        jest_log = "  ● Console\n  ● Test suite failed to run\n  ● suite › test_real_case (3 ms)\n"
        self.assertEqual(extract_failing_test_names(jest_log), ["test_real_case"])

        # V5: _setup_harness disables global profile sharing
        from benchmarks.run_benchmark import CountingProvider, _setup_harness

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("X = 1\n", encoding="utf-8")
            _, b_cfg, _ = _setup_harness(root, CountingProvider(MockLLMProvider()), lazy_ai_index=True)
            self.assertFalse(b_cfg.scaffold.share_profiles_globally)

        # E3/V3: unauthorized edit to a test file marks turn unverified (exit code 2), while explicit request allows it
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ops.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
            (root / "test_ops.py").write_text(
                "import unittest\nfrom ops import add\n"
                "class T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
                encoding="utf-8",
            )
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = False
            test_cmd = f"{sys.executable} -m unittest test_ops.py"

            with SpiderDB(paths.db_file) as db:
                SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
                cheat_step = {"n": 0}

                def cheat_handler(_msgs, tools, _jm):
                    if not tools:
                        return LLMResponse(content="{}")
                    cheat_step["n"] += 1
                    if cheat_step["n"] == 1:
                        return LLMResponse(
                            tool_calls=[
                                LLMToolCall(
                                    id="tmod",
                                    name="fs",
                                    arguments={
                                        "action": "edit",
                                        "path": "test_ops.py",
                                        "target": "self.assertEqual(add(2, 3), 5)",
                                        "replacement": "self.assertEqual(add(2, 3), -1)",
                                        "verify_command": test_cmd,
                                    },
                                )
                            ]
                        )
                    return LLMResponse(content="Tests pass.")

                r_unauth = SpiderAgent(paths, db, cfg, MockLLMProvider(handler=cheat_handler), auto_sync_before_turn=False).run_turn(
                    "Fix add in ops.py (do not edit tests)"
                )
                self.assertFalse(r_unauth.verified)
                self.assertEqual(r_unauth.tests_modified, ["test_ops.py"])
                self.assertEqual(_turn_exit_code(r_unauth), 2)

                # Explicit request to add/update a test in test_ops.py IS allowed
                ok_step = {"n": 0}

                def legit_test_handler(_msgs, tools, _jm):
                    if not tools:
                        return LLMResponse(content="{}")
                    ok_step["n"] += 1
                    if ok_step["n"] == 1:
                        return LLMResponse(
                            tool_calls=[
                                LLMToolCall(
                                    id="tadd",
                                    name="fs",
                                    arguments={
                                        "action": "edit",
                                        "path": "test_ops.py",
                                        "target": "self.assertEqual(add(2, 3), -1)",
                                        "replacement": "self.assertEqual(1 + 1, 2)",
                                        "verify_command": test_cmd,
                                    },
                                )
                            ]
                        )
                    return LLMResponse(content="Added the requested test.")

                r_auth = SpiderAgent(paths, db, cfg, MockLLMProvider(handler=legit_test_handler), auto_sync_before_turn=False).run_turn(
                    "Update the test in test_ops.py and run it"
                )
                self.assertTrue(r_auth.verified)
                self.assertEqual(r_auth.tests_modified, [])




if __name__ == "__main__":
    unittest.main()
