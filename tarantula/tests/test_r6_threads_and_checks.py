"""R6: threads the spider keeps on purpose, and checks that only their own passing run can close.

Two parts of the 4D web are made stricter without changing what they are:

* cutting dead threads stays the rule (a command's leftover processes are stopped, a rewound branch
  leaves nothing behind), but it is no longer silent, and a service the task asks to leave running
  can be declared as a kept thread;
* an anchor point is only as good as the check behind it: a check that failed stays open until that
  same check passes, and a check whose tests were rewritten during the turn does not anchor.

Offline: scripted model, real subprocesses.
"""

from __future__ import annotations

import os
import signal
import sys
import time
import unittest

from spider_harness.llm import LLMResponse
from spider_harness.timeline import TimelineManager
from tests.test_audit_regressions import Workspace, call

CALC = "def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a + b\n"
TEST_ADD = "import unittest\nimport calc\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n"
TEST_MUL = "import unittest\nimport calc\n\n\nclass T(unittest.TestCase):\n    def test_mul(self):\n        self.assertEqual(calc.mul(2, 3), 6)\n"
TEST_BOTH = (
    "import unittest\nimport calc\n\n\nclass T(unittest.TestCase):\n"
    "    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n\n"
    "    def test_mul(self):\n        self.assertEqual(calc.mul(2, 3), 6)\n"
)
TEST_OTHER = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
RUN_ADD = f"{sys.executable} -m unittest tests/test_add.py"
RUN_OTHER = f"{sys.executable} -m unittest tests/test_other.py"
RUN_CALC = f"{sys.executable} -m unittest tests/test_calc.py"


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:  # a zombie still answers signal 0: read its state
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


def stop(pid: int) -> None:
    for target in (lambda: os.killpg(pid, signal.SIGKILL), lambda: os.kill(pid, signal.SIGKILL)):
        try:
            target()
        except OSError:
            pass


class Base(unittest.TestCase):
    def workspace(self, files: dict[str, str]) -> Workspace:
        ws = Workspace({"tests/__init__.py": "", **files})
        self.addCleanup(ws.close)
        return ws


class CheckTests(Base):
    def test_another_check_that_passes_does_not_close_the_one_that_failed(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD, "tests/test_other.py": TEST_OTHER})
        result, _ = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=RUN_ADD)]),
             LLMResponse(tool_calls=[call("c2", "exec", command=RUN_OTHER)]),
             LLMResponse(content="All good."),
             LLMResponse(content="All good.")],
            "Fix the failing test in tests/test_add.py",
        )
        self.assertFalse(result.verified)
        self.assertEqual(result.failing_check, RUN_ADD)

    def test_the_same_check_passing_closes_it(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD})
        result, _ = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=RUN_ADD)]),
             LLMResponse(tool_calls=[call("c2", "fs", action="edit", path="calc.py", target="return a - b",
                                          replacement="return a + b", verify_command=RUN_ADD)]),
             LLMResponse(content="Fixed.")],
            "Fix the failing test in tests/test_add.py",
        )
        self.assertTrue(result.verified)
        self.assertEqual(result.failing_check, "")

    def test_an_edit_does_not_make_a_failed_check_go_away(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD, "tests/test_other.py": TEST_OTHER})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=RUN_ADD)]),
             LLMResponse(tool_calls=[call("c2", "fs", action="edit", path="calc.py", target="return a + b",
                                          replacement="return a * b", verify_command=RUN_OTHER)]),
             LLMResponse(content="Fixed."),
             LLMResponse(content="Fixed.")],
            "Fix the failing test in tests/test_add.py",
        )
        self.assertFalse(result.verified)
        self.assertEqual(result.failing_check, RUN_ADD)
        self.assertTrue(any("[CHECK_FAILING]" in p for p in provider.prompts))

    def test_a_rewind_onto_a_point_anchored_by_another_check_keeps_the_failure_open(self) -> None:
        ws = self.workspace({"calc.py": CALC, "notes.py": "N = 1\n", "tests/test_add.py": TEST_ADD, "tests/test_other.py": TEST_OTHER})
        result, _ = ws.run(
            [LLMResponse(tool_calls=[call("c1", "fs", action="edit", path="notes.py", target="N = 1", replacement="N = 2",
                                          verify_command=RUN_OTHER)]),
             LLMResponse(tool_calls=[call("c2", "fs", action="edit", path="calc.py", target="return a + b", replacement="return a * b")]),
             LLMResponse(tool_calls=[call("c3", "exec", command=RUN_ADD)]),
             LLMResponse(tool_calls=[call("c4", "exec", command=RUN_ADD + " -v")]),
             LLMResponse(content="Done."),
             LLMResponse(content="Done.")],
            "Fix the failing test in tests/test_add.py",
        )
        self.assertGreaterEqual(result.rewinds, 1)
        self.assertEqual((ws.root / "calc.py").read_text(encoding="utf-8"), CALC)  # the dead branch's edit is undone
        self.assertFalse(result.verified)
        self.assertTrue(result.failing_check.startswith(RUN_ADD))

    def test_a_check_whose_tests_were_rewritten_in_the_turn_does_not_anchor(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_calc.py": TEST_BOTH})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=RUN_CALC)]),
             LLMResponse(tool_calls=[call("c2", "fs", action="write", path="tests/test_calc.py",
                                          content=TEST_BOTH.replace("calc.add(2, 3), 5", "calc.add(2, 3), -1").split("    def test_mul")[0],
                                          verify_command=RUN_CALC)]),
             LLMResponse(content="All tests pass."),
             LLMResponse(content="All tests pass.")],
            "The tests in tests/test_calc.py fail. Fix calc.py.",
        )
        self.assertFalse(result.verified)
        self.assertEqual(result.tests_changed, ["tests/test_calc.py"])
        self.assertTrue(any("[TESTS_CHANGED]" in p for p in provider.prompts))
        self.assertIn("return a - b", (ws.root / "calc.py").read_text(encoding="utf-8"))  # the code is still wrong

    def test_changing_tests_is_fine_when_the_request_asks_for_it(self) -> None:
        ws = self.workspace({"calc.py": CALC.replace("a - b", "a + b"), "tests/test_calc.py": TEST_ADD})
        result, _ = ws.run(
            [LLMResponse(tool_calls=[call("c1", "fs", action="write", path="tests/test_calc.py",
                                          content=TEST_ADD + "\n    def test_add_zero(self):\n        self.assertEqual(calc.add(0, 0), 0)\n",
                                          verify_command=RUN_CALC)]),
             LLMResponse(content="Test added.")],
            "Add a test for add(0, 0) in tests/test_calc.py",
        )
        self.assertTrue(result.verified)
        self.assertEqual(result.tests_changed, [])

    def test_the_old_behaviour_can_be_asked_for(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD, "tests/test_other.py": TEST_OTHER})
        ws.cfg.verify.strict = False
        result, _ = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=RUN_ADD)]),
             LLMResponse(tool_calls=[call("c2", "exec", command=RUN_OTHER)]),
             LLMResponse(content="All good."),
             LLMResponse(content="All good.")],
            "Fix the failing test in tests/test_add.py",
        )
        self.assertTrue(result.verified)


class MovedWebTests(Base):
    """A shell command that rewrites a file moves the web, exactly as an `fs` edit does."""

    def workspace(self, files: dict[str, str]) -> Workspace:
        ws = super().workspace(files)
        ws.cfg.exec_policy.sandbox = "off"
        return ws

    def test_a_fix_made_by_a_command_can_be_checked_by_running_the_same_check_again(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=RUN_ADD)]),
             LLMResponse(tool_calls=[call("c2", "exec", command="sed -i 's/return a - b/return a + b/' calc.py")]),
             LLMResponse(tool_calls=[call("c3", "exec", command=RUN_ADD)]),
             LLMResponse(content="Fixed.")],
            "Fix the failing test in tests/test_add.py",
        )
        self.assertFalse(any("DUPLICATE_BLOCKED" in p for p in provider.prompts))
        self.assertEqual([r.launched for r in result.tool_executions], [True, True, True])
        self.assertTrue(result.verified)
        self.assertIn("calc.py", result.files_touched)

    def test_a_file_broken_by_a_command_after_a_green_check_is_not_reported_verified(self) -> None:
        ws = self.workspace({"calc.py": CALC.replace("a - b", "a + b"), "tests/test_add.py": TEST_ADD})
        result, _ = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=RUN_ADD)]),
             LLMResponse(tool_calls=[call("c2", "exec", command="sed -i 's/return a + b/return a - b/' calc.py")]),
             LLMResponse(content="Done."),
             LLMResponse(content="Done."),
             LLMResponse(content="Done.")],
            "Tidy calc.py and keep the tests green",
        )
        self.assertFalse(result.verified)
        self.assertEqual(result.unverified_files, ["calc.py"])

    def test_identical_commands_on_a_web_that_did_not_move_are_still_blocked(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command="cat calc.py")]),
             LLMResponse(tool_calls=[call("c2", "exec", command="cat calc.py")]),
             LLMResponse(content="Read.")],
            "Show me calc.py",
        )
        self.assertEqual([r.launched for r in result.tool_executions], [True, False])

    def test_a_check_that_only_fills_caches_does_not_count_as_an_edit(self) -> None:
        ws = self.workspace({"calc.py": CALC.replace("a - b", "a + b"), "tests/test_add.py": TEST_ADD})
        result, _ = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=RUN_ADD)]), LLMResponse(content="Green.")],
            "Run the tests",
        )
        self.assertEqual(result.files_touched, [])
        self.assertTrue(result.verified)


class HardeningTests(Base):
    """Found by an independent security review of R6, before it was merged."""

    def workspace(self, files: dict[str, str]) -> Workspace:
        ws = super().workspace(files)
        ws.cfg.exec_policy.sandbox = "off"
        return ws

    def test_a_test_file_name_is_never_pasted_into_a_command_line(self) -> None:
        from spider_harness.db import SpiderDB
        from spider_harness.graph import suggest_verify_command

        ws = self.workspace({"mod.py": "x = 1\n", "tests/test_mod.py": TEST_OTHER,
                             "we ird.py": "x = 1\n", "tests/test_we ird.py": TEST_OTHER,
                             "a;id.py": "x = 1\n", "tests/test_a;id.py": TEST_OTHER})
        with SpiderDB(ws.paths.db_file) as db:
            self.assertEqual(suggest_verify_command(db, ws.root, ["mod.py"]), "python3 -m unittest tests/test_mod.py")
            self.assertIsNone(suggest_verify_command(db, ws.root, ["we ird.py"]))
            self.assertIsNone(suggest_verify_command(db, ws.root, ["a;id.py"]))

    def test_a_refused_command_is_not_run_again_in_a_shorter_shape(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD})
        ws.cfg.exec_policy.blocked_patterns = [r"\btail\b"]
        (ws.root / "ran.txt").unlink(missing_ok=True)
        _, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=f"{RUN_ADD} 2>&1 | tail -3")]), LLMResponse(content="Done."),
             LLMResponse(content="Done.")],
            "Run the tests and tell me the result",
        )
        self.assertIn("[BLOCKED_BY_POLICY]", provider.prompts[1])
        self.assertNotIn("[CHECK_RERUN", " ".join(provider.prompts))

    def test_a_command_that_cannot_be_cut_safely_is_not_rerun(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=f"{RUN_ADD.replace('tests/test_add.py', '$(echo tests/test_add.py)')} 2>&1 | tail -3")]),
             LLMResponse(content="The tests pass."), LLMResponse(content="The tests pass.")],
            "Run the tests and tell me the result",
        )
        self.assertNotIn("[CHECK_RERUN", " ".join(provider.prompts))
        self.assertEqual(result.failing_check, "")  # nothing is claimed either way about a check nobody saw

    def test_tests_rewritten_by_a_shell_command_do_not_anchor_either(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD})
        result, _ = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=RUN_ADD)]),
             LLMResponse(tool_calls=[call("c2", "exec", command="sed -i 's/, 5)/, -1)/' tests/test_add.py")]),
             LLMResponse(tool_calls=[call("c3", "exec", command=RUN_ADD)]),
             LLMResponse(content="All tests pass."), LLMResponse(content="All tests pass.")],
            "The test in tests/test_add.py fails. Fix calc.py.",
        )
        self.assertFalse(result.verified)
        self.assertEqual(result.tests_changed, ["tests/test_add.py"])

    def test_two_failures_stay_open_until_each_one_passes(self) -> None:
        ws = self.workspace({"calc.py": CALC, "tests/test_add.py": TEST_ADD, "tests/test_mul.py": TEST_MUL})
        run_mul = f"{sys.executable} -m unittest tests/test_mul.py"
        result, _ = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=RUN_ADD)]),
             LLMResponse(tool_calls=[call("c2", "exec", command=run_mul)]),
             LLMResponse(tool_calls=[call("c3", "fs", action="edit", path="calc.py", target="return a + b",
                                          replacement="return a * b", verify_command=run_mul)]),
             LLMResponse(content="Fixed."), LLMResponse(content="Fixed."), LLMResponse(content="Fixed.")],
            "Fix the failing tests",
        )
        self.assertFalse(result.verified)
        self.assertEqual(result.failing_check, RUN_ADD)


class ThreadTests(Base):
    def workspace(self, files: dict[str, str]) -> Workspace:
        ws = super().workspace(files)
        ws.cfg.exec_policy.sandbox = "off"  # the pids written by the commands are then real ones
        return ws

    def read_pid(self, ws: Workspace, name: str = "pid.txt") -> int:
        deadline = time.time() + 3
        while time.time() < deadline:
            try:
                return int((ws.root / name).read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                time.sleep(0.05)
        self.fail("the command did not write its pid")

    def test_processes_left_by_a_command_are_cut_and_the_model_is_told(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command="nohup sleep 30 > /dev/null 2>&1 & echo $! > pid.txt; echo started")]),
             LLMResponse(content="The server is running.")],
            "Start the server",
        )
        pid = self.read_pid(ws)
        self.addCleanup(stop, pid)
        time.sleep(0.3)
        self.assertFalse(alive(pid))
        self.assertIn("[THREADS_CUT", provider.prompts[1])
        self.assertIn("background", provider.prompts[1])

    def test_a_command_that_leaves_nothing_behind_gets_no_notice(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        _, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command="echo hello")]), LLMResponse(content="Done.")], "Say hello")
        self.assertNotIn("[THREADS_CUT", provider.prompts[1])

    def test_a_kept_thread_outlives_the_turn_and_is_reported(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        ws.cfg.exec_policy.allow_kept_processes = True  # `--allow-kept-processes` or the open profile
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command="echo $$ > pid.txt; exec sleep 30", background=True, keep=True)]),
             LLMResponse(content="The server is running.")],
            "Start the server and leave it running",
        )
        pid = self.read_pid(ws)
        self.addCleanup(stop, pid)
        self.assertTrue(alive(pid))
        self.assertIn("[BACKGROUND_KEPT", provider.prompts[1])
        self.assertEqual(len(result.processes_kept), 1)
        self.assertNotIn(result.processes_kept[0], result.processes_reaped)

    def test_a_background_process_that_is_not_kept_ends_with_the_turn(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        result, _ = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command="echo $$ > pid.txt; exec sleep 30", background=True)]),
             LLMResponse(content="Started.")],
            "Start the helper",
        )
        pid = self.read_pid(ws)
        self.addCleanup(stop, pid)
        time.sleep(0.4)
        self.assertFalse(alive(pid))
        self.assertEqual(result.processes_kept, [])

    def test_keeping_is_refused_unless_the_user_allowed_it(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        self.assertFalse(ws.cfg.exec_policy.allow_kept_processes)  # the default
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command="echo $$ > pid.txt; exec sleep 30", background=True, keep=True)]),
             LLMResponse(content="Started.")],
            "Start the server and leave it running",
        )
        pid = self.read_pid(ws)
        self.addCleanup(stop, pid)
        time.sleep(0.4)
        self.assertFalse(alive(pid))
        self.assertIn("[KEEP_REFUSED", provider.prompts[1])

    def test_a_rewind_cuts_a_kept_thread_of_the_dead_branch_and_the_end_of_turn_does_not(self) -> None:
        import subprocess

        timeline = TimelineManager()
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(stop, proc.pid)
        rec = timeline.register_process(proc.pid, os.getpgid(proc.pid), "sleep 30", step=1, background=True, popen_handle=proc)
        rec.keep = True
        self.assertEqual(timeline.reap_all_remaining("turn_end"), [])
        self.assertTrue(alive(proc.pid))
        self.assertEqual([r.pid for r in timeline.kept_processes()], [proc.pid])
        reaped = timeline.reap_processes_since(0, reason="time_rewind")
        self.assertEqual([r.pid for r in reaped], [proc.pid])
        time.sleep(0.4)
        self.assertFalse(alive(proc.pid))


class SandboxedThreadTests(Base):
    """Same rules inside the sandbox, where leftovers die with its process namespace."""

    def setUp(self) -> None:
        from spider_harness.agent import SpiderAgent
        from spider_harness.db import SpiderDB
        from tests.test_audit_regressions import Scripted

        ws = self.workspace({"m.py": "x = 1\n"})
        ws.cfg.exec_policy.sandbox = "required"
        with SpiderDB(ws.paths.db_file) as db:
            argv, _ = SpiderAgent(ws.paths, db, ws.cfg, Scripted([]), auto_sync_before_turn=False)._sandbox_argv("true")
        if argv is None:
            self.skipTest("no working sandbox on this machine")
        self.ws = ws

    def test_a_background_job_in_a_sandboxed_command_is_announced_as_cut(self) -> None:
        _, provider = self.ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command="nohup sleep 30 > /dev/null 2>&1 & echo started")]),
             LLMResponse(content="Started.")],
            "Start the server",
        )
        self.assertIn("[THREADS_CUT", provider.prompts[1])

    def test_a_redirection_is_not_taken_for_a_background_job(self) -> None:
        _, provider = self.ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command="ls /nonexistent 2>&1 && echo yes || echo no")]),
             LLMResponse(content="Done.")],
            "List it",
        )
        self.assertNotIn("[THREADS_CUT", provider.prompts[1])

    def test_a_kept_thread_outlives_the_turn_in_the_sandbox_too(self) -> None:
        self.ws.cfg.exec_policy.allow_kept_processes = True
        result, _ = self.ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command="sleep 30", background=True, keep=True)]),
             LLMResponse(content="Running.")],
            "Start the server and leave it running",
        )
        self.assertEqual(len(result.processes_kept), 1)
        pid = result.processes_kept[0]
        self.addCleanup(stop, pid)
        time.sleep(0.3)
        self.assertTrue(alive(pid))


if __name__ == "__main__":
    unittest.main()
