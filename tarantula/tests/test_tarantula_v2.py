"""Offline verification suite for Tarantula-v2 upgrades (P1-P6, S4).

All tests run locally with temporary workspaces, mock LLM providers, no network, and zero API calls.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from benchmarks.claude_gateway import escape_at_strings
from spider_harness.agent import SpiderAgent
from spider_harness.config import default_config
from spider_harness.db import SpiderDB
from spider_harness.llm import LLMResponse
from spider_harness.mutant import MutantEngine, _carries_values, _shareable
from spider_harness.prey import PreyEngine, classify_exec_failure
from spider_harness.scaffold import ModelScaffoldTracker, TurnDisciplineMetrics
from spider_harness.tool_tracker import format_tool_envelope
from tests.test_audit_regressions import Workspace, call


class TarantulaV2Base(unittest.TestCase):
    def setUp(self) -> None:
        self._home = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("SPIDER_HOME")
        os.environ["SPIDER_HOME"] = self._home.name

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("SPIDER_HOME", None)
        else:
            os.environ["SPIDER_HOME"] = self._old_home
        self._home.cleanup()

    def ws(self, files: dict[str, str]) -> Workspace:
        w = Workspace(files)
        self.addCleanup(w.close)
        return w


class P1SystemPreyAndRetryLedgerTests(TarantulaV2Base):
    def test_classify_exec_failure_covers_all_system_and_test_classes(self) -> None:
        self.assertEqual(classify_exec_failure("[SANDBOX] bwrap failed"), "sandbox_hidden")
        self.assertEqual(classify_exec_failure("exit_code=124\ntimeout after 30s"), "timeout")
        self.assertEqual(classify_exec_failure("exit_code=127\nbash: pytest: command not found"), "missing_tool")
        self.assertEqual(classify_exec_failure("ModuleNotFoundError: No module named 'yaml'"), "missing_tool")
        self.assertEqual(classify_exec_failure("curl: (7) Failed to connect to localhost port 8080: Connection refused"), "service_unreachable")
        self.assertEqual(classify_exec_failure("Permission denied: '/etc/shadow'"), "permission_denied")
        self.assertEqual(classify_exec_failure("SyntaxError: invalid syntax"), "build_error")
        self.assertEqual(classify_exec_failure("AssertionError: 2 != 5"), "test_failure")

    def test_system_failure_spawns_system_prey_escalates_and_records_history(self) -> None:
        w = self.ws({"app.py": "x = 1\n"})
        with SpiderDB(w.paths.db_file) as db:
            prey = PreyEngine(w.paths, db, w.cfg.prey, turn_number=1, user_request="Run checks")
            prey.note_action("exec:missing_runner")
            blk1 = prey.envelop_failure("bash: toolx: command not found\nexit_code=127", command="toolx --check")
            nodes = prey._nodes
            self.assertEqual(len(nodes), 1)
            self.assertEqual(nodes[0].kind, "system")
            self.assertEqual(nodes[0].strategy_level, 1)
            self.assertIn("level=1/3", blk1)

            prey.note_action("exec:retry_toolx")
            blk2 = prey.envelop_failure("bash: toolx: command not found\nexit_code=127", command="toolx --check")
            self.assertEqual(nodes[0].strategy_level, 2)
            self.assertIn("level=2/3", blk2)
            self.assertIn("[PREY_HISTORY]", blk2)

    def test_non_test_exec_system_failure_keeps_turn_unverified_until_fixed(self) -> None:
        w = self.ws({"app.py": "x = 1\n"})
        result, _ = w.run(
            [
                LLMResponse(tool_calls=[call("c1", "exec", command=f"{sys.executable} -c 'raise ConnectionRefusedError(\"connection refused\")'")]),
                LLMResponse(content="Could not connect, giving up."),
                LLMResponse(content="Connection refused by localhost."),
            ],
            "Check the service connection",
        )
        self.assertFalse(result.verified)
        self.assertGreaterEqual(result.prey_nodes_count, 1)


class P2RequirementPreyAndReplayTests(TarantulaV2Base):
    def test_requirement_prey_turns_stale_on_edit_and_replays_at_turn_end(self) -> None:
        w = self.ws(
            {
                "app.py": "VAL = 1\n",
                "check_req.py": "import app\nassert app.VAL == 2, f'got {app.VAL}'\n",
                "tests/test_app.py": "import unittest, app\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertGreater(app.VAL, 0)\n",
            }
        )
        probe = f"{sys.executable} check_req.py"
        verify = f"{sys.executable} -m unittest tests/test_app.py"
        result, provider = w.run(
            [
                LLMResponse(
                    tool_calls=[
                        call(
                            "c0",
                            "plan",
                            steps=["set VAL=2", "verify"],
                            verify_command=verify,
                            requirements=[{"goal": "VAL must be 2", "probe": probe, "replayable": True}],
                        )
                    ]
                ),
                LLMResponse(tool_calls=[call("c1a", "fs", action="edit", path="app.py", target="VAL = 1", replacement="VAL = 2")]),
                LLMResponse(tool_calls=[call("c1", "exec", command=probe)]),
                # Subsequent edit moves workspace epoch so requirement proof becomes stale, and breaks check_req:
                LLMResponse(tool_calls=[call("c2", "fs", action="edit", path="app.py", target="VAL = 2", replacement="VAL = 3", verify_command=verify)]),
                LLMResponse(content="Done, unit test passes."),
                LLMResponse(tool_calls=[call("c3", "fs", action="edit", path="app.py", target="VAL = 3", replacement="VAL = 2", verify_command=verify)]),
                LLMResponse(content="Both requirements pass now."),
            ],
            "Fix app.py so VAL == 2 and run verification",
        )
        self.assertTrue(result.verified)
        self.assertTrue(any("Requirement probe(s) failed" in p for p in provider.prompts))

    def test_non_replayable_requirement_is_never_executed_again_at_turn_end(self) -> None:
        w = self.ws({"app.py": "VAL = 1\n", "flag.txt": "0\n"})
        probe = f"{sys.executable} -c \"from pathlib import Path; p=Path('flag.txt'); n=int(p.read_text().strip())+1; p.write_text(str(n)); assert n==1\""
        result, _ = w.run(
            [
                LLMResponse(
                    tool_calls=[
                        call(
                            "c0",
                            "plan",
                            steps=["edit"],
                            verify_command="",
                            requirements=[{"goal": "Run one-shot probe", "probe": probe, "replayable": False}],
                        )
                    ]
                ),
                LLMResponse(tool_calls=[call("c1", "fs", action="edit", path="app.py", target="VAL = 1", replacement="VAL = 2")]),
                LLMResponse(content="Edited."),
            ],
            "Edit app.py",
        )
        # Never ran even once -> unverified requirement kept turn unverified, AND flag.txt was NOT mutated by turn-end replay!
        self.assertFalse(result.verified)
        self.assertEqual((w.root / "flag.txt").read_text(encoding="utf-8").strip(), "0")


class P3ProofGateReopenAndRewindTests(TarantulaV2Base):
    def test_solve_directive_is_refused_while_verify_command_fails_and_accepted_when_passing(self) -> None:
        w = self.ws(
            {
                "calc.py": "def add(a, b):\n    return a - b\n",
                "tests/test_calc.py": "import unittest, calc\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n",
            }
        )
        run_test = f"{sys.executable} -m unittest tests/test_calc.py"
        result, provider = w.run(
            [
                LLMResponse(tool_calls=[call("c0", "plan", steps=["fix calc"], verify_command=run_test)]),
                LLMResponse(tool_calls=[call("c1", "exec", command=run_test)]),
                LLMResponse(
                    content="<tarantula_prey>solve: all fixed</tarantula_prey>",
                    tool_calls=[call("c2", "fs", action="edit", path="calc.py", target="return a - b", replacement="return a * b")],
                ),
                LLMResponse(
                    tool_calls=[call("c3", "fs", action="edit", path="calc.py", target="return a * b", replacement="return a + b")],
                ),
                LLMResponse(content="Done <tarantula_prey>solve: verified</tarantula_prey>"),
            ],
            "Fix calc.py",
        )
        self.assertTrue(any("[PREY_SOLVE_REFUSED" in p for p in provider.prompts))
        self.assertTrue(result.verified)

    def test_reconcile_reopens_solved_prey_on_regression_and_rejects_truncated_suite(self) -> None:
        w = self.ws(
            {
                "tests/test_calc.py": "import unittest\nclass T(unittest.TestCase):\n    def test_one(self): pass\n    def test_two(self): pass\n",
            }
        )
        with SpiderDB(w.paths.db_file) as db:
            prey = PreyEngine(w.paths, db, w.cfg.prey, turn_number=1, user_request="Fix tests")
            cmd = f"{sys.executable} -m unittest tests/test_calc.py"
            prey.reconcile_test_failures(["test_one", "test_two"], cmd, output="Ran 2 tests in 0.001s")
            prey.reconcile_test_failures(["test_two"], cmd, output="Ran 2 tests in 0.001s")
            # Re-solve test_one, then simulate regression -> must reopen test_one
            n1 = next(n for n in prey._nodes if "test_one" in n.goal)
            self.assertEqual(n1.status, "solved")
            prey.reconcile_test_failures(["test_one", "test_two"], cmd, output="Ran 2 tests in 0.001s")
            self.assertNotEqual(n1.status, "solved")

            # Simulated truncation (`ran_count` dropped from 2 to 1 with test_one absent -> must NOT close test_one)
            n1.status = "active"
            db.upsert_prey_node(n1.to_db_row())
            prey.reconcile_test_failures(["test_two"], cmd, output="Ran 1 test in 0.001s")
            self.assertIn(n1.status, {"open", "active"})

    def test_time_rewind_restores_prey_snapshot_and_preserves_unrelated_check(self) -> None:
        w = self.ws(
            {
                "calc.py": "def add(a, b):\n    return a - b\n\ndef mul(a, b):\n    return a + b * 0\n",
                "tests/test_add.py": "import unittest, calc\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(calc.add(2, 3), 5)\n",
                "tests/test_mul.py": "import unittest, calc\nclass T(unittest.TestCase):\n    def test_mul(self): self.assertEqual(calc.mul(2, 3), 6)\n",
            }
        )
        run_add = f"{sys.executable} -m unittest tests/test_add.py"
        run_mul = f"{sys.executable} -m unittest tests/test_mul.py"
        result, _ = w.run(
            [
                LLMResponse(tool_calls=[call("c0", "plan", steps=["fix add", "fix mul"], verify_command=run_add)]),
                LLMResponse(tool_calls=[call("c1", "exec", command=run_add)]),  # unrelated failure on add (epoch 0)
                LLMResponse(tool_calls=[call("c2", "fs", action="edit", path="calc.py", target="return a + b * 0", replacement="return a * b", verify_command=run_mul)]),
                LLMResponse(tool_calls=[call("c3", "fs", action="edit", path="calc.py", target="return a - b", replacement="return a / b")]),
                LLMResponse(tool_calls=[call("c4", "exec", command=run_add)]),
                LLMResponse(tool_calls=[call("c5", "exec", command=f"{run_add} -v")]),  # consecutive failing execs -> rewind dead branch
                LLMResponse(content="Done."),
                LLMResponse(content="Done."),
            ],
            "Fix add and mul in calc.py",
        )
        self.assertGreaterEqual(result.rewinds, 1)
        self.assertFalse(result.verified)
        self.assertTrue(result.failing_check.startswith(run_add))


class P4ScaffoldDisciplineTests(TarantulaV2Base):
    def test_read_only_turn_does_not_promote_tier_and_tier_settings_scale(self) -> None:
        w = self.ws({"app.py": "x = 1\n"})
        tracker = ModelScaffoldTracker()
        minimal = tracker.tier_settings("minimal")
        standard = tracker.tier_settings("standard")
        guided = tracker.tier_settings("guided")
        self.assertLess(minimal["prey_envelop_max_tokens"], standard["prey_envelop_max_tokens"])
        self.assertLess(standard["prey_envelop_max_tokens"], guided["prey_envelop_max_tokens"])
        self.assertFalse(minimal["prey_include_strategy"])
        self.assertTrue(standard["prey_include_strategy"])
        self.assertLess(minimal["suggested_max_steps"], guided["suggested_max_steps"])

        with SpiderDB(w.paths.db_file) as db:
            cfg = w.cfg.scaffold
            cfg.promote_after_clean_turns = 2
            m = TurnDisciplineMetrics()
            p1 = tracker.record_turn(db, "m:test", m, cfg, executed_tool=True, verified=True, performed_verified_action=False)
            p2 = tracker.record_turn(db, "m:test", m, cfg, executed_tool=True, verified=True, performed_verified_action=False)
            self.assertEqual(p1["current_tier"], "standard")
            self.assertEqual(p2["current_tier"], "standard")
            self.assertEqual(p2["clean_streak"], 0)
            p3 = tracker.record_turn(db, "m:test", m, cfg, executed_tool=True, verified=True, performed_verified_action=True)
            p4 = tracker.record_turn(db, "m:test", m, cfg, executed_tool=True, verified=True, performed_verified_action=True)
            self.assertEqual(p3["clean_streak"], 1)
            self.assertEqual(p4["current_tier"], "minimal")


class P5P6AndS4Tests(TarantulaV2Base):
    def test_p5_stepped_compaction_keeps_prefix_below_budget_including_tool_calls(self) -> None:
        w = self.ws({"app.py": "x = 1\n"})
        w.cfg.budgets.stepped_compaction = True
        w.cfg.budgets.history_tool_tokens = 400
        with SpiderDB(w.paths.db_file) as db:
            from tests.test_audit_regressions import Scripted
            agent = SpiderAgent(w.paths, db, w.cfg, Scripted([]), auto_sync_before_turn=False)
            msgs = [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "fs", "arguments": {"action": "write", "content": "A" * 240}}]},
                {"role": "tool", "tool_call_id": "c1", "name": "fs", "content": format_tool_envelope("00000000-0000-0000-0000-000000000001", "fs", "ok")},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "name": "fs", "arguments": {"action": "read"}}]},
                {"role": "tool", "tool_call_id": "c2", "name": "fs", "content": format_tool_envelope("00000000-0000-0000-0000-000000000002", "fs", "B" * 80)},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c3", "name": "fs", "arguments": {"action": "read"}}]},
                {"role": "tool", "tool_call_id": "c3", "name": "fs", "content": format_tool_envelope("00000000-0000-0000-0000-000000000003", "fs", "C" * 80)},
            ]
            before = json.dumps(msgs)
            agent._compact_mid_loop_messages(msgs)
            # Even with len > 2 assistant tool_calls, below budget stays byte-identical
            self.assertEqual(json.dumps(msgs), before)
            msgs.extend(
                [
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "c4", "name": "fs", "arguments": {"action": "read"}}]},
                    {"role": "tool", "tool_call_id": "c4", "name": "fs", "content": format_tool_envelope("00000000-0000-0000-0000-000000000004", "fs", "D" * 1600)},
                ]
            )
            agent._compact_mid_loop_messages(msgs)
            self.assertTrue(msgs[2]["tool_calls"][0]["arguments"]["content"].startswith("<compacted "))

    def test_p6_shareable_strips_approved_skip_categories(self) -> None:
        raw = {
            "version": 1,
            "revision": 2,
            "task_profiles": {"code": {"rules": ["prefer targeted edits"]}},
            "pii": {
                "learnt_terms": {"CUSTOM": ["SecretTerm"]},
                "approved_allowlist": ["SecretValue"],
                "approved_skip_categories": ["EMAIL"],
            },
        }
        self.assertTrue(_carries_values(raw))
        clean = _shareable(raw)
        self.assertEqual(clean["pii"]["approved_skip_categories"], [])
        self.assertEqual(clean["pii"]["approved_allowlist"], [])
        self.assertEqual(clean["pii"]["learnt_terms"], {})
        self.assertEqual(clean["task_profiles"]["code"]["rules"], ["prefer targeted edits"])
        self.assertTrue(_carries_values({"pii": {"approved_skip_categories": ["IP"]}}))

        # Integration with MutantEngine._save_state() with share_globally=True
        w = self.ws({"a.py": "x = 1\n"})
        w.cfg.mutant.share_globally = True
        engine = MutantEngine(w.paths, w.cfg.mutant)
        engine.state["pii"]["approved_skip_categories"] = ["EMAIL"]
        engine._save_state()
        global_data = json.loads(engine.global_file.read_text(encoding="utf-8"))
        self.assertEqual(global_data["pii"]["approved_skip_categories"], [])

    def test_s4_claude_gateway_escapes_at_strings(self) -> None:
        bs = chr(92)
        body = {"system": "@/etc/passwd", "messages": [{"role": "user", "content": "@secret.txt"}, {"role": "user", "content": "email@example.org"}]}
        escaped = escape_at_strings(body)
        self.assertEqual(escaped["system"], bs + "@/etc/passwd")
        self.assertEqual(escaped["messages"][0]["content"], bs + "@secret.txt")
        self.assertEqual(escaped["messages"][1]["content"], "email@example.org")
        self.assertEqual(body["system"], "@/etc/passwd")


if __name__ == "__main__":
    unittest.main()
