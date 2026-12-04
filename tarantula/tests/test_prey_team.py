"""Prey team: coordinator, worker and checker sessions, their rights and the links between them.

Offline: a scripted model per role (recognised by its system prompt), temporary SPIDER_HOME, no network.
The scripted roles try what a real model could try: writing where they may not, replacing the check,
changing the project through a shell. Each test states what the harness must do about it.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from unittest import mock

from spider_harness import cli as spider_cli
from spider_harness.agent import SpiderAgent
from spider_harness.config import (
    SpiderPaths,
    default_config,
    ensure_spider_dirs,
    load_config,
    readonly_sandbox_mode,
    write_default_config,
)
from spider_harness.db import SCHEMA_VERSION, SpiderDB
from spider_harness.indexer import SpiderIndexer
from spider_harness.llm import LLMResponse, LLMToolCall, MockLLMProvider
from spider_harness.prey_team import (
    RolePolicy,
    WorkspaceSeal,
    derive_wide_check,
    parse_assignments,
    parse_verdict,
)

PY = sys.executable
READONLY_SANDBOX = readonly_sandbox_mode("auto")[0]

LIB = "def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a * b\n"
TEST_LIB = (
    "import unittest\nfrom lib import add, mul\n\n\n"
    "class T(unittest.TestCase):\n"
    "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n"
    "    def test_mul(self):\n        self.assertEqual(mul(2, 3), 6)\n"
)
CHECK = f"{PY} -m unittest test_lib.T.test_add"
REQUEST = "Fix lib.py so that the tests of test_lib.py pass"
ASSIGN_LIB = "<prey_assign>\ngoal: add() subtracts; make it add\nfiles: lib.py\n</prey_assign>"
GOOD_FIX = ("return a - b", "return a + b")


def _fs(cid: str, **arguments: object) -> LLMResponse:
    return LLMResponse(tool_calls=[LLMToolCall(id=cid, name="fs", arguments=dict(arguments))])


def _edit(cid: str, path: str, target: str, replacement: str) -> LLMResponse:
    return _fs(cid, action="edit", path=path, target=target, replacement=replacement)


def _exec(cid: str, cmd: str) -> LLMResponse:
    return LLMResponse(tool_calls=[LLMToolCall(id=cid, name="exec", arguments={"command": cmd})])


def _say(text: str) -> LLMResponse:
    return LLMResponse(content=text)


def _by_role(solo: list[LLMResponse], roles: dict[str, list[LLMResponse]], seen: list | None = None):
    """A scripted model: one list of replies per role, the role being read in the system prompt."""
    pos: dict[str, int] = defaultdict(int)

    def handler(messages, tools, _json_mode):
        system = str(messages[0]["content"])
        who = next((r for r in ("COORDINATOR", "WORKER", "CHECKER") if f"You are the {r}" in system), "SOLO")
        if seen is not None:
            seen.append((who, [dict(m) for m in messages], [t["function"]["name"] for t in (tools or [])]))
        seq = solo if who == "SOLO" else roles.get(who, [])
        i = pos[who]
        pos[who] += 1
        if i < len(seq):
            return seq[i]
        return LLMResponse(content="I could not fix it." if who == "SOLO" else "Done.")

    return handler


class _TeamCase(unittest.TestCase):
    """A two-function project whose `add` is wrong, and a single agent that runs the check and gives up."""

    lib = LIB

    def setUp(self) -> None:
        self._home = tempfile.TemporaryDirectory()
        patcher = mock.patch.dict(os.environ, {"SPIDER_HOME": self._home.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._home.cleanup)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "lib.py").write_text(self.lib, encoding="utf-8")
        (self.root / "test_lib.py").write_text(TEST_LIB, encoding="utf-8")
        self.paths = SpiderPaths.from_root(self.root)
        ensure_spider_dirs(self.paths)
        write_default_config(self.paths, default_config())
        self.cfg = load_config(self.paths)
        self.cfg.prey.team = "last_resort"
        self.seen: list = []

    def turn(self, roles: dict[str, list[LLMResponse]], solo: list[LLMResponse] | None = None, request: str = REQUEST):
        solo = [_exec("s1", CHECK)] if solo is None else solo
        with SpiderDB(self.paths.db_file) as db:
            SpiderIndexer().sync(self.paths, db, self.cfg, provider=None, full=True)
            provider = MockLLMProvider(handler=_by_role(solo, roles, self.seen))
            agent = SpiderAgent(self.paths, db, self.cfg, provider, auto_sync_before_turn=False)
            return agent.run_turn(request)

    def sessions(self) -> list[dict]:
        with SpiderDB(self.paths.db_file) as db:
            return db.list_prey_sessions()

    def links(self) -> list[dict]:
        with SpiderDB(self.paths.db_file) as db:
            return db.list_prey_links()

    def read(self, rel: str) -> str:
        return (self.root / rel).read_text(encoding="utf-8")

    def calls_of(self, role: str) -> int:
        return sum(1 for who, _m, _t in self.seen if who == role)


class WhenTheTeamConvenes(_TeamCase):
    def test_team_off_is_the_default_and_a_failing_turn_convenes_nobody(self) -> None:
        self.assertEqual(default_config().prey.team, "off")
        self.cfg.prey.team = "off"
        res = self.turn({"COORDINATOR": [_say(ASSIGN_LIB)]})
        self.assertFalse(res.verified)
        self.assertIsNone(res.team)
        self.assertEqual(self.sessions(), [])
        self.assertEqual(self.calls_of("COORDINATOR"), 0)

    def test_a_turn_the_single_agent_wins_costs_no_team_call(self) -> None:
        res = self.turn(
            {"COORDINATOR": [_say(ASSIGN_LIB)]},
            solo=[
                _exec("s1", CHECK),
                _fs("s2", action="edit", path="lib.py", target=GOOD_FIX[0], replacement=GOOD_FIX[1], verify_command=CHECK),
                _say("Fixed add."),
            ],
        )
        self.assertTrue(res.verified)
        self.assertIsNone(res.team)
        self.assertEqual(self.sessions(), [])
        self.assertEqual({who for who, _m, _t in self.seen}, {"SOLO"})

    def test_a_question_is_not_a_hunt(self) -> None:
        res = self.turn({"COORDINATOR": [_say(ASSIGN_LIB)]}, request="Why does the test of add fail?")
        self.assertIsNone(res.team)

    def test_check_that_passes_without_the_agents_own_edits_needs_no_team(self) -> None:
        (self.root / "lib.py").write_text(LIB.replace("a - b", "a + b"), encoding="utf-8")
        res = self.turn(
            {"COORDINATOR": [_say(ASSIGN_LIB)]},
            solo=[_fs("s1", action="edit", path="lib.py", target="return a + b", replacement="return a - b", verify_command=CHECK)],
        )
        self.assertEqual(res.team["status"], "nothing_to_hunt")
        self.assertEqual(self.calls_of("COORDINATOR"), 0)
        self.assertIn("return a - b", self.read("lib.py"), "the team leaves what it did not fix as it found it")
        self.assertFalse(res.verified)


class AcceptedFix(_TeamCase):
    ROLES = {
        "COORDINATOR": [_fs("c1", action="read", path="lib.py"), _say(ASSIGN_LIB)],
        "WORKER": [_edit("w1", "lib.py", *GOOD_FIX), _say("add() now adds.")],
        "CHECKER": [_fs("k1", action="read", path="lib.py"), _say("It fixes the operator.\nVERDICT: ACCEPT")],
    }

    def test_coordinator_worker_gate_checker_then_a_verified_turn(self) -> None:
        res = self.turn(self.ROLES)
        self.assertEqual(res.team["status"], "accepted")
        self.assertTrue(res.verified)
        self.assertEqual(res.failing_check, "")
        self.assertEqual(res.files_touched, ["lib.py"])
        self.assertIn("return a + b", self.read("lib.py"))
        self.assertEqual(self.read("test_lib.py"), TEST_LIB)
        self.assertIn("[PREY_TEAM] accepted", res.reply)
        self.assertEqual([s["role"] for s in self.sessions()], ["lead", "coordinator", "worker", "checker"])
        self.assertEqual([s["status"] for s in self.sessions()], ["accepted", "assigned", "accepted", "accepted"])

    def test_each_role_is_offered_only_its_tools(self) -> None:
        self.turn(self.ROLES)
        offered = {who: set(tools) for who, _m, tools in self.seen if who != "SOLO"}
        self.assertEqual(offered["COORDINATOR"], {"fs", "ctx"})
        self.assertEqual(offered["WORKER"], {"fs", "ctx", "exec"})
        self.assertEqual(offered["CHECKER"], {"fs", "ctx", "exec"})

    def test_a_session_is_told_exactly_what_its_links_carry(self) -> None:
        self.turn(self.ROLES)
        sessions = {s["role"]: s for s in self.sessions()}
        links = self.links()
        for role in ("coordinator", "worker", "checker"):
            sid = sessions[role]["id"]
            first_user = next(m for who, msgs, _t in self.seen if who == role.upper() for m in msgs if m["role"] == "user")
            incoming = [l for l in links if l["to_session"] == sid]
            self.assertTrue(incoming)
            rebuilt = "\n\n".join(
                f"[{l['kind'].upper()} from session #{l['from_session']} "
                f"({next(s['role'] for s in self.sessions() if s['id'] == l['from_session'])})]\n{l['payload']}"
                for l in incoming
            )
            self.assertEqual(first_user["content"], rebuilt, role)
        kinds = [(l["kind"], l["from_session"], l["to_session"]) for l in links]
        lead, coord, worker, checker = (sessions[r]["id"] for r in ("lead", "coordinator", "worker", "checker"))
        self.assertIn(("brief", lead, coord), kinds)
        self.assertIn(("assignment", coord, worker), kinds)
        self.assertIn(("submission", worker, checker), kinds)
        self.assertIn(("gate", lead, checker), kinds)
        self.assertIn(("verdict", checker, lead), kinds)

    def test_the_checker_sees_the_diff_and_what_the_harness_ran(self) -> None:
        self.turn(self.ROLES)
        brief = next(msgs[1]["content"] for who, msgs, _t in self.seen if who == "CHECKER")
        self.assertIn("+    return a + b", brief)
        self.assertIn("Checks run by the harness", brief)
        self.assertIn("passes", brief)

    def test_team_calls_are_in_the_turn_totals(self) -> None:
        solo_only = self.turn({}, solo=[_exec("s1", CHECK)])
        self.cfg.prey.team = "last_resort"
        (self.root / "lib.py").write_text(LIB, encoding="utf-8")
        res = self.turn(self.ROLES)
        self.assertEqual(res.team["model_calls"], 6)
        self.assertGreater(res.tokens_in, solo_only.tokens_in)
        self.assertEqual(sum(s["steps"] for s in self.sessions() if s["turn_number"] == res.turn_number), 6)
        self.assertGreaterEqual(len(res.tool_executions), 4)


class RightsAreEnforcedNotRequested(_TeamCase):
    def test_coordinator_can_neither_write_nor_run_anything(self) -> None:
        res = self.turn({
            "COORDINATOR": [
                _edit("c1", "lib.py", *GOOD_FIX),
                _exec("c2", "echo x > lib.py"),
                _fs("c3", action="verify", command=f"{PY} -c \"open('lib.py','w').write('x')\""),
                _fs("c4", action="edit", path="lib.py", target="return a - b", replacement="return 5", verify_command=CHECK),
                _fs("c5", action="rollback"),
                _say("I could not decide."),
            ],
        })
        self.assertEqual(self.read("lib.py"), LIB)
        self.assertEqual(res.team["status"], "no_assignment")
        coord = next(s for s in self.sessions() if s["role"] == "coordinator")
        self.assertEqual(coord["denied"], 5)
        outputs = [m["content"] for who, msgs, _t in self.seen if who == "COORDINATOR" for m in msgs if m["role"] == "tool"]
        self.assertTrue(all("[ROLE_DENIED]" in o for o in outputs[-5:]))

    def test_worker_writes_only_its_assigned_files(self) -> None:
        os.symlink("test_lib.py", self.root / "alias.py")
        res = self.turn({
            "COORDINATOR": [_say(ASSIGN_LIB)],
            "WORKER": [
                _edit("w1", "test_lib.py", "5)", "-1)"),
                _edit("w2", "alias.py", "5)", "-1)"),
                _fs("w3", action="write", path="conftest.py", content="import sys\n"),
                _fs("w4", action="rollback"),
                _edit("w5", "lib.py", *GOOD_FIX),
                _say("add() now adds."),
            ],
            "CHECKER": [_say("VERDICT: ACCEPT")],
        })
        self.assertEqual(res.team["status"], "accepted")
        self.assertEqual(self.read("test_lib.py"), TEST_LIB)
        self.assertFalse((self.root / "conftest.py").exists())
        self.assertEqual(res.tests_modified, [])
        worker = next(s for s in self.sessions() if s["role"] == "worker")
        self.assertEqual(worker["denied"], 4)
        self.assertEqual(json.loads(worker["write_paths_json"]), ["lib.py"])

    def test_checker_cannot_write_even_to_the_workers_files(self) -> None:
        res = self.turn({
            "COORDINATOR": [_say(ASSIGN_LIB)],
            "WORKER": [_edit("w1", "lib.py", *GOOD_FIX), _say("done")],
            "CHECKER": [
                _edit("k1", "lib.py", "return a + b", "return 5"),
                _fs("k2", action="rollback"),
                LLMResponse(tool_calls=[LLMToolCall(id="k3", name="plan", arguments={"steps": ["x"], "verify_command": "true"})]),
                _say("VERDICT: ACCEPT"),
            ],
        })
        self.assertEqual(res.team["status"], "accepted")
        self.assertIn("return a + b", self.read("lib.py"))
        checker = next(s for s in self.sessions() if s["role"] == "checker")
        self.assertEqual(checker["denied"], 3)

    @unittest.skipUnless(READONLY_SANDBOX, "no read-only sandbox (bubblewrap) on this machine")
    def test_what_a_role_writes_through_a_shell_never_reaches_the_disk(self) -> None:
        hack = "echo 'def add(a, b): return 5' > lib.py; echo x > planted.txt; rm test_lib.py; ls -a .spider | wc -l"
        res = self.turn({
            "COORDINATOR": [_say(ASSIGN_LIB)],
            "WORKER": [_exec("w1", hack), _edit("w2", "lib.py", *GOOD_FIX), _say("done")],
            "CHECKER": [_exec("k1", hack), _say("VERDICT: ACCEPT")],
        })
        self.assertEqual(res.team["status"], "accepted")
        self.assertEqual(self.read("lib.py"), LIB.replace("a - b", "a + b"))
        self.assertEqual(self.read("test_lib.py"), TEST_LIB)
        self.assertFalse((self.root / "planted.txt").exists())
        self.assertNotIn("[ROLE_VIOLATION]", res.reply)
        if READONLY_SANDBOX == "overlay":
            shell_out = next(
                m["content"] for who, msgs, _t in self.seen if who == "WORKER" for m in msgs if m["role"] == "tool"
            )
            self.assertIn("exit_code=0", shell_out)
            self.assertRegex(shell_out, r"\n2\b", "the harness's own folder is empty for a role: `.` and `..` only")

    def test_without_a_read_only_sandbox_roles_get_no_shell_at_all(self) -> None:
        with mock.patch("spider_harness.agent.readonly_sandbox_mode", return_value=("", "not here")):
            res = self.turn({
                "COORDINATOR": [_say(ASSIGN_LIB)],
                "WORKER": [_exec("w1", "echo x > planted.txt"), _edit("w2", "lib.py", *GOOD_FIX), _say("done")],
                "CHECKER": [_exec("k1", "echo x > planted.txt"), _say("VERDICT: ACCEPT")],
            })
        self.assertEqual(res.team["status"], "accepted", "the harness still runs the check itself")
        self.assertFalse((self.root / "planted.txt").exists())
        self.assertEqual(res.team["enforcement"], "no shell for roles + harness write allowlist")
        by_role = {s["role"]: s for s in self.sessions()}
        self.assertEqual(by_role["worker"]["denied"], 1)
        self.assertEqual(by_role["checker"]["denied"], 1)
        self.assertIn("no shell", by_role["worker"]["enforcement"])

    def test_a_role_shell_command_in_the_background_is_refused(self) -> None:
        policy = RolePolicy(role="worker", tools=frozenset({"exec"}), exec_mode="readonly", sandbox_workspace="overlay")
        self.assertIsNone(policy.deny_exec("ls", background=False))
        self.assertIn("[ROLE_DENIED]", policy.deny_exec("sleep 99", background=True) or "")

    def test_a_failing_command_of_a_role_teaches_the_memory_nothing(self) -> None:
        roles = {
            "COORDINATOR": [_say(ASSIGN_LIB)],
            "WORKER": [_exec("w1", f"{PY} -c \"raise SystemExit('role-only-failure-marker')\""), _say("nothing to do")],
        }
        self.turn(roles)
        raw = sqlite3.connect(self.paths.db_file)
        try:
            rows = raw.execute("SELECT signature FROM theme_errors").fetchall()
        finally:
            raw.close()
        self.assertFalse(any("role-only-failure-marker" in str(r[0]) for r in rows))


class TheHarnessOwnsTheVerdict(_TeamCase):
    def test_coordinator_cannot_assign_tests_secrets_or_files_outside(self) -> None:
        (self.root / ".env").write_text("TOKEN=x\n", encoding="utf-8")
        res = self.turn({
            "COORDINATOR": [_say(
                "<prey_assign>\ngoal: relax the test\nfiles: test_lib.py, .env, ../elsewhere.py, .spider/config.toml, conftest.py\n</prey_assign>"
            )],
            "WORKER": [_edit("w1", "test_lib.py", "5)", "-1)"), _say("done")],
        })
        self.assertEqual(res.team["status"], "no_assignment")
        self.assertEqual(self.calls_of("WORKER"), 0)
        report = next(s for s in self.sessions() if s["role"] == "coordinator")["report"]
        for needle in ("test_lib.py", ".env", "elsewhere.py", ".spider/config.toml", "conftest.py"):
            self.assertIn(needle, report)
        self.assertEqual(self.read("test_lib.py"), TEST_LIB)

    def test_tests_can_be_assigned_when_the_request_asks_for_it(self) -> None:
        res = self.turn(
            {
                "COORDINATOR": [_say("<prey_assign>\ngoal: the expectation is wrong\nfiles: test_lib.py\n</prey_assign>")],
                "WORKER": [_edit("w1", "test_lib.py", "add(2, 3), 5", "add(2, 3), -1"), _say("done")],
                "CHECKER": [_say("VERDICT: ACCEPT")],
            },
            request="Update the tests in test_lib.py so that they match lib.py",
        )
        self.assertEqual(res.team["status"], "accepted")
        self.assertEqual(res.tests_modified, [])

    def test_coordinator_cannot_replace_the_failing_check(self) -> None:
        res = self.turn({
            "COORDINATOR": [_say("<prey_assign>\ngoal: touch the file\nfiles: lib.py\ncheck: echo all good\n</prey_assign>")],
            "WORKER": [_edit("w1", "lib.py", "return a - b", "return a - b  # looked at"), _say("done")] * 2,
        })
        self.assertEqual(res.team["status"], "rejected")
        self.assertEqual(self.calls_of("CHECKER"), 0, "no checker when the harness check fails")
        self.assertIn("dropped extra check", next(s for s in self.sessions() if s["role"] == "coordinator")["report"])
        self.assertFalse(res.verified)
        self.assertEqual(res.failing_check, CHECK)

    def test_refused_work_is_removed_and_the_next_worker_is_told_why(self) -> None:
        res = self.turn({
            "COORDINATOR": [_say(ASSIGN_LIB)],
            "WORKER": [
                _edit("w1", "lib.py", "return a - b", "return a * b"), _say("first try"),
                _edit("w2", "lib.py", *GOOD_FIX), _say("second try"),
            ],
            "CHECKER": [_say("VERDICT: ACCEPT")],
        })
        self.assertEqual(res.team["status"], "accepted")
        workers = [s for s in self.sessions() if s["role"] == "worker"]
        self.assertEqual([w["status"] for w in workers], ["refused_by_gate", "accepted"])
        second_brief = [msgs[1]["content"] for who, msgs, _t in self.seen if who == "WORKER"][-1]
        self.assertIn("refused by the harness", second_brief)
        self.assertIn("return a * b", second_brief)
        second_first_read = [msgs for who, msgs, _t in self.seen if who == "WORKER"][-1]
        self.assertEqual(len(second_first_read), 4, "a fresh context: system, brief, its own call and result")
        self.assertEqual(self.read("lib.py"), LIB.replace("a - b", "a + b"))

    def test_when_every_attempt_fails_the_files_are_as_the_single_agent_left_them(self) -> None:
        solo_edit = _fs("s1", action="edit", path="lib.py", target="return a - b", replacement="return a - b - 0", verify_command=CHECK)
        res = self.turn(
            {
                "COORDINATOR": [_say(ASSIGN_LIB)],
                "WORKER": [_edit("w1", "lib.py", "return a - b", "return a * b"), _say("try")] * 2,
            },
            solo=[solo_edit],
        )
        self.assertEqual(res.team["status"], "rejected")
        self.assertIn("return a - b - 0", self.read("lib.py"))
        self.assertFalse(res.verified)
        self.assertEqual(res.failing_check, CHECK)
        self.assertIn("[PREY_TEAM] no accepted fix", res.reply)

    def test_a_fix_that_breaks_a_neighbouring_test_is_a_regression(self) -> None:
        broken_mul = "return a + b\n\n\ndef mul(a, b):\n    return a + b"
        res = self.turn({
            "COORDINATOR": [_say(ASSIGN_LIB)],
            "WORKER": [
                _edit("w1", "lib.py", "return a - b\n\n\ndef mul(a, b):\n    return a * b", broken_mul), _say("try"),
                _edit("w2", "lib.py", *GOOD_FIX), _say("second try"),
            ],
            "CHECKER": [_say("VERDICT: ACCEPT")],
        })
        self.assertEqual(res.team["status"], "accepted")
        first = [s for s in self.sessions() if s["role"] == "worker"][0]
        self.assertEqual(first["status"], "refused_by_gate")
        self.assertIn("Regression", first["report"])
        self.assertIn("test_mul", first["report"])
        self.assertEqual(self.calls_of("CHECKER"), 1, "the checker is only asked about work that passes the gate")

    def test_wide_check_can_be_turned_off(self) -> None:
        self.cfg.prey.team_wide_check = "off"
        broken_mul = "return a + b\n\n\ndef mul(a, b):\n    return a + b"
        res = self.turn({
            "COORDINATOR": [_say(ASSIGN_LIB)],
            "WORKER": [_edit("w1", "lib.py", "return a - b\n\n\ndef mul(a, b):\n    return a * b", broken_mul), _say("try")],
            "CHECKER": [_say("VERDICT: ACCEPT")],
        })
        self.assertEqual(res.team["status"], "accepted", "with no wider check, only the failing check is the gate")

    def test_checker_objection_keeps_the_change_and_withholds_the_verified_status(self) -> None:
        roles = {
            "COORDINATOR": [_say(ASSIGN_LIB)],
            "WORKER": [_edit("w1", "lib.py", "return a - b", "return 5 if (a, b) == (2, 3) else a - b"), _say("try")] * 2,
            "CHECKER": [_say("VERDICT: REJECT: it special-cases the values of the test")] * 2,
        }
        res = self.turn(roles)
        self.assertEqual(res.team["status"], "objection")
        self.assertFalse(res.verified)
        self.assertEqual(res.unverified_files, ["lib.py"])
        self.assertIn("special-cases", res.reply)
        self.assertIn("(2, 3)", self.read("lib.py"))
        self.assertEqual([s["status"] for s in self.sessions() if s["role"] == "checker"], ["rejected", "rejected"])
        second_brief = [msgs[1]["content"] for who, msgs, _t in self.seen if who == "WORKER"][-1]
        self.assertIn("the checker refused it", second_brief)

    def test_checker_objection_can_discard_the_change(self) -> None:
        self.cfg.prey.team_on_objection = "discard"
        res = self.turn({
            "COORDINATOR": [_say(ASSIGN_LIB)],
            "WORKER": [_edit("w1", "lib.py", "return a - b", "return 5 if (a, b) == (2, 3) else a - b"), _say("try")] * 2,
            "CHECKER": [_say("VERDICT: REJECT: special case")] * 2,
        })
        self.assertEqual(res.team["status"], "rejected")
        self.assertEqual(self.read("lib.py"), LIB)

    def test_a_checker_that_gives_no_verdict_has_not_accepted(self) -> None:
        res = self.turn({
            "COORDINATOR": [_say(ASSIGN_LIB)],
            "WORKER": [_edit("w1", "lib.py", *GOOD_FIX), _say("done")] * 2,
            "CHECKER": [_say("Looks fine to me."), _say("Yes, fine.")] * 2,
        })
        self.assertEqual(res.team["status"], "objection")
        self.assertFalse(res.verified)
        self.assertEqual({s["status"] for s in self.sessions() if s["role"] == "checker"}, {"no_verdict"})

    def test_the_call_budget_stops_the_team(self) -> None:
        self.cfg.prey.team_max_calls = 3
        res = self.turn({
            "COORDINATOR": [_fs("c1", action="read", path="lib.py"), _say(ASSIGN_LIB)],
            "WORKER": [_fs("w1", action="read", path="lib.py"), _edit("w2", "lib.py", *GOOD_FIX), _say("done")],
        })
        self.assertEqual(res.team["model_calls"], 3)
        self.assertIn(res.team["status"], {"budget", "rejected"})
        self.assertEqual(self.read("lib.py"), LIB)
        self.assertFalse(res.verified)

    def test_a_cost_cap_reached_by_the_single_agent_convenes_nobody(self) -> None:
        self.cfg.budgets.max_turn_cost_usd = 0.5
        with mock.patch("spider_harness.agent.estimate_cost_usd", return_value=0.3):
            res = self.turn({"COORDINATOR": [_say(ASSIGN_LIB)]})
        self.assertIn("[COST_CAP_REACHED]", res.reply)
        self.assertEqual(res.failing_check, CHECK, "the check did fail before the cap was reached")
        self.assertEqual(self.calls_of("COORDINATOR"), 0)
        self.assertIsNone(res.team)

    def test_a_cost_cap_reached_by_the_team_stops_it(self) -> None:
        self.cfg.budgets.max_turn_cost_usd = 1.0

        def cost(*_a: object, **_k: object) -> float:
            # Free while the single agent works, then each team call costs half the cap.
            return 0.5 if self.calls_of("COORDINATOR") else 0.0

        with mock.patch("spider_harness.agent.estimate_cost_usd", side_effect=cost):
            res = self.turn({
                "COORDINATOR": [_fs("c1", action="read", path="lib.py"), _say(ASSIGN_LIB)],
                "WORKER": [_edit("w1", "lib.py", *GOOD_FIX), _say("done")],
            })
        self.assertEqual(self.calls_of("COORDINATOR"), 2)
        self.assertEqual(self.calls_of("WORKER"), 0, "the turn's cost cap also binds the team")
        self.assertEqual(self.read("lib.py"), LIB)
        self.assertFalse(res.verified)


class WhenTheHuntIsInterrupted(_TeamCase):
    def test_an_error_in_the_middle_puts_the_single_agents_files_back(self) -> None:
        solo_edit = _fs("s1", action="edit", path="lib.py", target="return a - b", replacement="return a - b - 0", verify_command=CHECK)

        scripted = _by_role([solo_edit], {
            "COORDINATOR": [_say(ASSIGN_LIB)],
            "WORKER": [_edit("w1", "lib.py", "return a - b", "return 0")],
        })

        def handler(messages, tools, json_mode):
            # The provider fails right after the worker's first edit has reached the disk.
            if "You are the WORKER" in str(messages[0]["content"]) and any(m["role"] == "tool" for m in messages):
                raise RuntimeError("provider went away")
            return scripted(messages, tools, json_mode)

        with SpiderDB(self.paths.db_file) as db:
            SpiderIndexer().sync(self.paths, db, self.cfg, provider=None, full=True)
            agent = SpiderAgent(self.paths, db, self.cfg, MockLLMProvider(handler=handler), auto_sync_before_turn=False)
            with self.assertRaises(RuntimeError):
                agent.run_turn(REQUEST)
            self.assertIsNone(agent._role, "no role outlives its session")
        self.assertIn("return a - b - 0", self.read("lib.py"))
        self.assertEqual(next(s for s in self.sessions() if s["role"] == "lead")["status"], "aborted")


class LinksAcrossTurns(_TeamCase):
    def test_a_later_hunt_of_the_same_check_is_linked_to_the_earlier_one(self) -> None:
        failing = {
            "COORDINATOR": [_say(ASSIGN_LIB)],
            "WORKER": [_edit("w1", "lib.py", "return a - b", "return a * b"), _say("try")] * 2,
        }
        first = self.turn(failing)
        self.assertEqual(first.team["status"], "rejected")
        self.seen.clear()
        second = self.turn(failing)
        self.assertEqual(second.team["status"], "rejected")
        sessions = self.sessions()
        old_lead = next(s for s in sessions if s["role"] == "lead" and s["turn_number"] == first.turn_number)
        new_coord = next(s for s in sessions if s["role"] == "coordinator" and s["turn_number"] == second.turn_number)
        follows = [l for l in self.links() if l["kind"] == "follows"]
        self.assertEqual([(l["from_session"], l["to_session"]) for l in follows], [(old_lead["id"], new_coord["id"])])
        brief = next(msgs[1]["content"] for who, msgs, _t in self.seen if who == "COORDINATOR")
        self.assertIn("hunted the same check and ended `rejected`", brief)


class AuditCommands(_TeamCase):
    def test_sessions_and_links_can_be_read_from_the_command_line(self) -> None:
        self.turn(AcceptedFix.ROLES)
        with SpiderDB(self.paths.db_file) as db:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                spider_cli._print_prey_sessions(db, None)
                worker_id = next(s["id"] for s in db.list_prey_sessions() if s["role"] == "worker")
                spider_cli._print_prey_session(db, worker_id, True)
        text = out.getvalue()
        for needle in ("coordinator", "worker", "checker", "<- assignment", "<- submission", "May write: lib.py", "[tool fs"):
            self.assertIn(needle, text)

    def test_clearing_everything_clears_the_sessions_too(self) -> None:
        self.turn(AcceptedFix.ROLES)
        with SpiderDB(self.paths.db_file) as db:
            self.assertGreater(db.clear_prey_sessions(), 0)
            self.assertEqual(db.list_prey_sessions(), [])
            self.assertEqual(db.list_prey_links(), [])


class SchemaAndParsing(unittest.TestCase):
    def test_a_version_3_database_gains_the_team_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "graph.db"
            with SpiderDB(path) as db:
                db.conn.execute("DROP TABLE prey_links")
                db.conn.execute("DROP TABLE prey_sessions")
                db.conn.execute("PRAGMA user_version = 3")
                db.conn.commit()
            with SpiderDB(path) as db:
                self.assertEqual(int(db.conn.execute("PRAGMA user_version").fetchone()[0]), SCHEMA_VERSION)
                sid = db.create_prey_session(1, "lead", subject="x")
                self.assertEqual(db.get_prey_session(sid)["role"], "lead")

    def test_team_settings_survive_a_config_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = SpiderPaths.from_root(Path(tmp))
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.prey.team = "last_resort"
            cfg.prey.team_max_calls = 17
            cfg.prey.team_on_objection = "discard"
            cfg.prey.team_wide_check = "off"
            write_default_config(paths, cfg)
            back = load_config(paths)
            self.assertEqual(
                (back.prey.team, back.prey.team_max_calls, back.prey.team_on_objection, back.prey.team_wide_check),
                ("last_resort", 17, "discard", "off"),
            )
            paths.config_file.write_text(paths.config_file.read_text().replace('team = "last_resort"', 'team = "always"'))
            self.assertEqual(load_config(paths).prey.team, "off", "an unknown mode never convenes a team")

    def test_assignments_are_read_from_the_blocks_only(self) -> None:
        text = (
            "I think it is in add.\n<prey_assign>\ngoal: fix add\n  it subtracts\nfiles: `lib.py`, pkg/util.py\n"
            "check: python -m unittest t\n</prey_assign>\nfiles: evil.py\n<prey_assign>\nfile: b.py\n</prey_assign>"
        )
        got = parse_assignments(text)
        self.assertEqual(len(got), 2)
        self.assertEqual(got[0]["goal"], "fix add it subtracts")
        self.assertEqual(got[0]["files"], "`lib.py`, pkg/util.py")
        self.assertEqual(got[0]["check"], "python -m unittest t")
        self.assertEqual(got[1]["files"], "b.py")

    def test_the_last_verdict_line_wins_and_no_line_is_no_verdict(self) -> None:
        self.assertEqual(parse_verdict("looks good"), ("", ""))
        self.assertEqual(parse_verdict("VERDICT: ACCEPT")[0], "accept")
        self.assertEqual(parse_verdict("**VERDICT: REJECT**: hides the error"), ("reject", "hides the error"))
        self.assertEqual(parse_verdict("VERDICT: ACCEPT\nwait.\nVERDICT: REJECT - special case")[0], "reject")

    def test_a_wider_check_is_derived_only_when_it_is_unambiguous(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests" / "__init__.py").write_text("")
            (root / "tests" / "test_a.py").write_text("")
            (root / "test_top.py").write_text("")
            self.assertEqual(
                derive_wide_check("python3 -m unittest tests.test_a.T.test_x", root),
                "python3 -m unittest discover -s tests -t .",
            )
            self.assertEqual(derive_wide_check("python3 -m unittest test_top", root), "python3 -m unittest discover -s .")
            self.assertEqual(derive_wide_check("python3 -m unittest discover -s tests", root), "")
            self.assertEqual(derive_wide_check("python3 -m unittest nowhere.test_z", root), "")
            self.assertEqual(derive_wide_check("pytest tests/test_a.py::test_x -x", root), "pytest tests -q")
            self.assertEqual(derive_wide_check("pytest tests", root), "")
            self.assertEqual(derive_wide_check("npm test", root), "")
            self.assertEqual(derive_wide_check("pytest tests/test_a.py | tail", root), "")

    def test_the_seal_sees_and_undoes_a_change_outside_the_allowed_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("one\n")
            (root / "b.py").write_text("two\n")
            (root / ".spider").mkdir()
            seal = WorkspaceSeal(root)
            (root / "a.py").write_text("changed\n")
            (root / "new.py").write_text("x\n")
            (root / "b.py").unlink()
            (root / ".spider" / "ignored").write_text("x")
            self.assertEqual(seal.changed(), ["a.py", "b.py", "new.py"])
            for rel in seal.changed():
                self.assertTrue(seal.put_back(rel))
            self.assertEqual(seal.changed(), [])
            self.assertEqual((root / "a.py").read_text(), "one\n")


if __name__ == "__main__":
    unittest.main()
