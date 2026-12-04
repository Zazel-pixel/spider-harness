"""Calls the harness used to waste, found by reading the Terminal-Bench traces (PISTES-AMELIORATION.md, section 16).

Three things, each measured on 39 trials before being changed:
- a rewind after two failures in a row fired on commands that only look (`curl` on a server not up yet),
  wiped the conversation and deleted the files the model had just created;
- an absolute path inside the workspace was refused;
- the files of a turn were indexed with one model call each.

Offline: scripted model, temporary SPIDER_HOME, no network.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from spider_harness.agent import SpiderAgent, _is_probe_command
from spider_harness.config import SpiderPaths, default_config, ensure_spider_dirs, load_config, write_default_config
from spider_harness.db import SpiderDB
from spider_harness.indexer import SpiderIndexer
from spider_harness.llm import LLMResponse, LLMToolCall, MockLLMProvider
from spider_harness.timeline import TimelineManager

PY = sys.executable
LIB = "def add(a, b):\n    return a - b\n"
TEST_LIB = (
    "import unittest\nfrom lib import add\n\n\n"
    "class T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
)


def _fs(cid: str, **arguments: object) -> LLMResponse:
    return LLMResponse(tool_calls=[LLMToolCall(id=cid, name="fs", arguments=dict(arguments))])


def _exec(cid: str, cmd: str) -> LLMResponse:
    return LLMResponse(tool_calls=[LLMToolCall(id=cid, name="exec", arguments={"command": cmd})])


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self._home = tempfile.TemporaryDirectory()
        patcher = mock.patch.dict(os.environ, {"SPIDER_HOME": self._home.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._home.cleanup)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        (self.root / "lib.py").write_text(LIB, encoding="utf-8")
        (self.root / "test_lib.py").write_text(TEST_LIB, encoding="utf-8")
        self.paths = SpiderPaths.from_root(self.root)
        ensure_spider_dirs(self.paths)
        write_default_config(self.paths, default_config())
        self.cfg = load_config(self.paths)
        self.cfg.budgets.require_plan = False
        self.seen: list[tuple[bool, list[dict]]] = []

    def turn(self, steps: list[LLMResponse], request: str = "Set the project up and check it"):
        pos = {"i": 0}

        def handler(messages, tools, _json_mode):
            self.seen.append((bool(tools), [dict(m) for m in messages]))
            if not tools:
                # The indexer's own calls. A batch names its files as `=== FILE: path (` and expects them back.
                files = re.findall(r"=== FILE: (\S+) \(", str(messages[-1]["content"]))
                entry = {"summary": "a file", "keywords": ["pkg", "setup", "module", "code"], "themes": ["pkg"]}
                return LLMResponse(content=json.dumps({"files": {f: entry for f in files}} if files else entry))
            i = pos["i"]
            pos["i"] += 1
            return steps[i] if i < len(steps) else LLMResponse(content="Done.")

        with SpiderDB(self.paths.db_file) as db:
            SpiderIndexer().sync(self.paths, db, self.cfg, provider=None, full=True)
            agent = SpiderAgent(self.paths, db, self.cfg, MockLLMProvider(handler=handler), auto_sync_before_turn=False)
            return agent.run_turn(request)

    def prompts(self) -> str:
        """Everything the model was shown after the system prompt (which itself mentions the rewind tag)."""
        return "\n".join(
            str(m.get("content")) for with_tools, msgs in self.seen if with_tools for m in msgs if m["role"] != "system"
        )

    def rewind_note(self) -> str:
        return next(
            str(m["content"])
            for with_tools, msgs in self.seen
            if with_tools
            for m in msgs
            if m["role"] == "user" and str(m.get("content")).startswith("[TIME_REWIND]")
        )

    def tool_outputs(self) -> list[str]:
        last = [msgs for with_tools, msgs in self.seen if with_tools][-1]
        return [str(m["content"]) for m in last if m["role"] == "tool"]


class WhatCountsAsALook(unittest.TestCase):
    def test_commands_that_only_look(self) -> None:
        for cmd in (
            "ls -la /app",
            "cat /tmp/server.log | tail -20; echo ---; curl -s http://localhost:8080/simple/",
            "cd /app && grep -n 'def main' src/*.py | head -5",
            "pgrep -af pypi-server",
            "ps aux | grep -c '[p]ypiserver'",
            'python3 -c "import PIL; print(\'PIL\', PIL.__version__)" 2>&1',
            "which gcc python3; command -v uv",
            "curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/",
            "git status --short && git log --oneline -3",
            "pip show requests",
            "test -f out.txt",
            "find / -name 'board.png' 2>/dev/null",
            "sed -n '10,20p' main.c",
            "TZ=UTC date",
            "env | grep -i proxy",
            "command -v uv",
            "ls | sort | uniq -c",
            "date +%s",
        ):
            self.assertTrue(_is_probe_command(cmd), cmd)

    def test_commands_that_do_something(self) -> None:
        for cmd in (
            "false",
            "exit 3",
            "python3 -m unittest test_lib.py",
            "pip install build",
            "pytest -q",
            "ls > listing.txt",
            "cat a.txt >> b.txt",
            "curl -X POST http://localhost:8080/upload -d @x",
            "curl -O http://example.org/file.tgz",
            "curl -s -o page.html http://example.org/",
            "sed -i 's/a/b/' main.c",
            "find . -name '*.pyc' -delete",
            "rm -rf build",
            "python3 -c \"open('x','w').write('1')\"",
            "python3 script.py",
            "ls && make",
            "git commit -m x",
            "",
            # Words that look like a look and can act.
            "env X=1 pip install foo",
            "command make",
            "echo $(make install)",
            "ls `rm -rf build`",
            "cat <(make)",
            "awk 'BEGIN { system(\"make\") }'",
            "sort -o out.txt in.txt",
            "uniq in.txt out.txt",
            "find . -fprint listing.txt",
            "hostname newname",
            "date -s '2030-01-01'",
        ):
            self.assertFalse(_is_probe_command(cmd), cmd)


class ARewindNeedsFailedAttemptsNotFailedLooks(_Case):
    def test_two_looks_that_come_back_empty_do_not_rewind(self) -> None:
        res = self.turn([
            _exec("a", "ls /no/such/place/anywhere"),
            _exec("b", f'{PY} -c "import no_such_module_xyz"'),
        ])
        self.assertEqual(res.rewinds, 0)
        self.assertNotIn("[TIME_REWIND]", self.prompts())
        self.assertNotIn("[BLOCKED_PIVOT]", self.prompts())

    def test_a_failed_step_then_a_look_at_why_does_not_rewind(self) -> None:
        res = self.turn([
            _fs("w", action="write", path="notes.txt", content="first draft\n"),
            _exec("a", "false"),
            _exec("b", "cat /no/such/server.log; ls /no/such/place"),
        ])
        self.assertEqual(res.rewinds, 0)
        self.assertEqual((self.root / "notes.txt").read_text(encoding="utf-8"), "first draft\n")

    def test_a_look_between_two_failed_steps_does_not_reset_the_count(self) -> None:
        res = self.turn([_exec("a", "false"), _exec("b", "cat /no/such/server.log"), _exec("c", "exit 3")])
        self.assertEqual(res.rewinds, 1)

    def test_two_failed_steps_in_a_row_still_rewind(self) -> None:
        res = self.turn([_exec("a", "false"), _exec("b", "exit 3")])
        self.assertEqual(res.rewinds, 1)
        self.assertIn("[TIME_REWIND]", self.prompts())

    def test_a_declared_check_counts_whatever_it_looks_like(self) -> None:
        check = "grep -q NEVER_THERE lib.py"
        plan = LLMResponse(tool_calls=[LLMToolCall(id="p", name="plan", arguments={"steps": ["look"], "verify_command": check})])
        with_plan = self.turn([plan, _exec("a", check), _exec("b", "false")])
        self.assertEqual(with_plan.rewinds, 1, "the plan's own check failing is a failed attempt")
        self.seen.clear()
        without = self.turn([_exec("a", check), _exec("b", "false")])
        self.assertEqual(without.rewinds, 0, "the same command, declared nowhere, is a look")

    def test_two_paths_refused_by_the_harness_do_not_rewind(self) -> None:
        res = self.turn([
            _fs("a", action="read", path="/etc/hostname"),
            _fs("b", action="read", path="../outside.txt"),
        ])
        self.assertEqual(res.rewinds, 0)
        self.assertNotIn("[TIME_REWIND]", self.prompts())


class WhatARewindDoesToFiles(_Case):
    def rewinding_turn(self):
        return self.turn([
            _fs("w", action="write", path="pkg/__init__.py", content="VERSION = '0.1.0'\n"),
            _fs("e", action="edit", path="lib.py", target="return a - b", replacement="return a * b"),
            _exec("a", "false"),
            _exec("b", "exit 3"),
        ])

    def test_a_created_file_stays_and_an_existing_file_goes_back(self) -> None:
        res = self.rewinding_turn()
        self.assertEqual(res.rewinds, 1)
        self.assertEqual((self.root / "pkg" / "__init__.py").read_text(encoding="utf-8"), "VERSION = '0.1.0'\n")
        self.assertEqual((self.root / "lib.py").read_text(encoding="utf-8"), LIB)

    def test_the_model_is_told_which_is_which(self) -> None:
        self.rewinding_turn()
        note = self.rewind_note()
        self.assertIn("Files put back to that checkpoint (your later edits are gone): lib.py", note)
        self.assertIn("still on disk, unverified: pkg/__init__.py", note)
        self.assertIn("Read them before writing them again", note)

    def test_a_kept_file_is_still_an_unverified_edit(self) -> None:
        res = self.rewinding_turn()
        self.assertEqual(res.files_touched, ["pkg/__init__.py"])
        self.assertFalse(res.verified)
        self.assertEqual(res.unverified_files, ["pkg/__init__.py"])

    def test_a_check_that_failed_before_the_rewind_is_rerun_not_assumed(self) -> None:
        check = f"{PY} -m unittest test_lib.py"
        res = self.turn([
            _exec("c", check),
            _fs("w", action="write", path="notes.py", content="X = 1\n"),
            _fs("e", action="edit", path="lib.py", target="return a - b", replacement="return a * b"),
            _exec("a", "false"),
            _exec("b", "exit 3"),
        ], request="Fix lib.py so that test_lib.py passes")
        self.assertEqual(res.rewinds, 1)
        self.assertTrue((self.root / "notes.py").exists())
        self.assertEqual((self.root / "lib.py").read_text(encoding="utf-8"), LIB)
        # The check never ran on "old lib.py + new notes.py". The harness does not claim it fails there: it runs it.
        self.assertEqual(res.harness_rerun, "failed")
        self.assertIn("it still fails", res.reply)
        self.assertFalse(res.verified)

    def test_the_plan_survives_and_the_note_says_so(self) -> None:
        plan = LLMResponse(tool_calls=[LLMToolCall(id="p", name="plan", arguments={"steps": ["write", "check"], "verify_command": f"{PY} -m unittest test_lib.py"})])
        self.turn([plan, _fs("w", action="write", path="extra.py", content="X = 1\n"), _exec("a", "false"), _exec("b", "exit 3")])
        note = self.rewind_note()
        self.assertIn("Your plan is still active", note)
        self.assertIn("do not call `plan` again", note)

    def test_a_rollback_asked_by_the_model_still_removes_what_it_created(self) -> None:
        self.turn([
            _fs("w", action="write", path="scratch.py", content="X = 1\n"),
            _fs("r", action="rollback"),
        ])
        self.assertFalse((self.root / "scratch.py").exists())

    def test_keep_created_is_an_option_of_the_rollback_not_its_default(self) -> None:
        timeline = TimelineManager()
        timeline.mark_initial(2)
        timeline.capture_before_edit(self.root, "fresh.py", step=1, msg_index=2)
        (self.root / "fresh.py").write_text("X = 1\n", encoding="utf-8")
        self.assertEqual(timeline.rollback_files(self.root, keep_created=True), [])
        self.assertEqual(timeline.last_kept_created, ["fresh.py"])
        self.assertTrue((self.root / "fresh.py").exists())
        self.assertEqual(timeline.rollback_files(self.root), ["fresh.py"])
        self.assertEqual(timeline.last_kept_created, [])
        self.assertFalse((self.root / "fresh.py").exists())


class AbsolutePathsInsideTheWorkspace(_Case):
    def test_reading_and_editing_by_absolute_path_works(self) -> None:
        check = f"{PY} -m unittest test_lib.py"
        res = self.turn([
            _fs("r", action="read", path=str(self.root / "lib.py")),
            _fs("e", action="edit", path=str(self.root / "lib.py"), target="return a - b", replacement="return a + b", verify_command=check),
        ], request="Fix lib.py so that test_lib.py passes")
        self.assertIn("return a + b", (self.root / "lib.py").read_text(encoding="utf-8"))
        self.assertEqual(res.files_touched, ["lib.py"], "recorded under its relative name, like any edit")
        self.assertTrue(res.verified)
        self.assertNotIn("Relative path required", self.prompts())

    def test_a_new_file_can_be_written_by_absolute_path(self) -> None:
        self.turn([_fs("w", action="write", path=str(self.root / "pkg" / "mod.py"), content="X = 1\n")])
        self.assertEqual((self.root / "pkg" / "mod.py").read_text(encoding="utf-8"), "X = 1\n")

    def test_outside_stays_outside(self) -> None:
        outside = Path(self._home.name) / "secret.txt"
        outside.write_text("not for the agent\n", encoding="utf-8")
        os.symlink(outside, self.root / "door.txt")
        self.turn([
            _fs("a", action="read", path=str(outside)),
            _fs("b", action="read", path=str(self.root / "door.txt")),
            _fs("c", action="write", path="/tmp/spider-should-not-write-here.txt", content="x"),
        ])
        outs = self.tool_outputs()
        self.assertEqual(len(outs), 3)
        for out in outs:
            self.assertIn("Tool error `fs`", out)
            self.assertNotIn("not for the agent", out)
        self.assertFalse(Path("/tmp/spider-should-not-write-here.txt").exists())

    def test_the_guards_see_through_the_absolute_spelling(self) -> None:
        (self.root / ".env").write_text("TOKEN=abc\n", encoding="utf-8")
        res = self.turn([
            _fs("s", action="read", path=str(self.root / ".env")),
            _fs("t", action="edit", path=str(self.root / "test_lib.py"), target="5)", replacement="-1)"),
        ], request="Fix lib.py so that test_lib.py passes")
        self.assertIn("[BLOCKED_SENSITIVE]", self.prompts())
        self.assertNotIn("TOKEN=abc", self.prompts())
        self.assertEqual(res.tests_modified, ["test_lib.py"])
        self.assertFalse(res.verified)


class OneIndexCallForTheFilesOfATurn(_Case):
    def index_calls(self) -> int:
        return sum(1 for with_tools, msgs in self.seen if not with_tools and "indexer" in str(msgs[0].get("content")))

    def test_three_small_files_are_indexed_in_one_call(self) -> None:
        self.cfg.budgets.ai_index = True
        self.turn([
            _fs("a", action="write", path="pkg/__init__.py", content="def add(a, b):\n    return a + b\n"),
            _fs("b", action="write", path="pyproject.toml", content="[project]\nname = 'pkg'\nversion = '0.1.0'\n"),
            _fs("c", action="write", path="README.md", content="# pkg\n"),
        ])
        self.assertEqual(self.index_calls(), 1)

    def test_one_file_is_still_one_call(self) -> None:
        self.cfg.budgets.ai_index = True
        self.turn([_fs("a", action="write", path="solo.py", content="X = 1\n")])
        self.assertEqual(self.index_calls(), 1)


if __name__ == "__main__":
    unittest.main()
