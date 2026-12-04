"""Regression tests for the second pass (AUDIT.md section 11). Test names carry the remark number.

All tests are offline: mock LLM, temporary directories, no network, no API key.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from spider_harness import web_search
from spider_harness.agent import SpiderAgent, _changed_excerpt
from spider_harness.config import build_child_env
from spider_harness.db import SCHEMA_VERSION, SchemaTooNewError, SpiderDB, safe_fts_query
from spider_harness.graph import _FTS_STRONG_RATIO, ContextPacker
from spider_harness.indexer import SpiderIndexer
from spider_harness.config import ProviderConfig, default_config
from spider_harness.llm import ANTHROPIC_API_VERSION, AnthropicProvider, LLMProvider, LLMProviderError, LLMResponse, _anthropic_messages
from spider_harness.memory import ThemeMemoryManager
from spider_harness.tool_tracker import ToolExecutionTracker
from tests.test_audit_regressions import Scripted, Workspace, call

FAILING_CHECK = f"{sys.executable} -m unittest module_that_does_not_exist"


class SecondPassBase(unittest.TestCase):
    def setUp(self) -> None:
        self._home = tempfile.TemporaryDirectory()
        self._old_home = os.environ.get("SPIDER_HOME")
        os.environ["SPIDER_HOME"] = self._home.name  # never read or write the real ~/.spider

    def tearDown(self) -> None:
        if self._old_home is None:
            os.environ.pop("SPIDER_HOME", None)
        else:
            os.environ["SPIDER_HOME"] = self._old_home
        self._home.cleanup()

    def workspace(self, files: dict[str, str]) -> Workspace:
        ws = Workspace(files)
        self.addCleanup(ws.close)
        return ws

    def agent(self, ws: Workspace) -> SpiderAgent:
        db = SpiderDB(ws.paths.db_file)
        self.addCleanup(db.close)
        return SpiderAgent(ws.paths, db, ws.cfg, Scripted([]), auto_sync_before_turn=False)

    @staticmethod
    def last_message(prompt_json: str) -> str:
        return str(json.loads(prompt_json)[-1]["content"])


class LoopRemarks(SecondPassBase):
    # ------------------------------------------------------------------ remark 1: edit applied, check failing
    def test_rem1_an_applied_edit_whose_check_fails_says_it_is_on_disk(self) -> None:
        ws = self.workspace({"m.py": "def f():\n    return 1\n"})
        edit = dict(action="edit", path="m.py", target="return 1", replacement="return 2", verify_command=FAILING_CHECK)
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "fs", **edit)]),
             LLMResponse(tool_calls=[call("c2", "fs", **edit)]),
             LLMResponse(content="I stop here."),
             LLMResponse(content="I stop here.")],
            "Fix m.py",
        )
        self.assertEqual((ws.root / "m.py").read_text(encoding="utf-8"), "def f():\n    return 2\n")
        first = self.last_message(provider.prompts[1])
        self.assertIn("[EDIT_APPLIED_CHECK_FAILED]", first)
        self.assertIn("IS on disk", first)
        self.assertIn("2:     return 2", first)  # the file as it is now
        self.assertLess(first.index("File edited"), first.index("[EDIT_APPLIED_CHECK_FAILED]"))
        resent = self.last_message(provider.prompts[2])
        self.assertIn("[DUPLICATE_BLOCKED]", resent)
        self.assertIn("ALREADY APPLIED", resent)
        self.assertNotIn("status=failed", resent)
        self.assertFalse(result.verified)

    def test_rem1_a_plain_duplicate_keeps_its_wording(self) -> None:
        tracker = ToolExecutionTracker()
        first = tracker.record_launched(1, 1, tracker.new_uuid(), "exec", {"command": "ls"}, "p1", status="failed")
        tracker.remember_output(first.call_uuid, "exit_code=1")
        _, plain = tracker.record_blocked(1, 2, "exec", {"command": "ls"}, "p2", first)
        self.assertIn("status=failed", plain)
        self.assertNotIn("ALREADY APPLIED", plain)
        _, applied = tracker.record_blocked(1, 3, "fs", {"action": "edit"}, "p3", first, original_mutated=True)
        self.assertIn("ALREADY APPLIED", applied)
        self.assertIn("does not fix the problem", applied)

    def test_rem1_a_target_replaced_by_an_earlier_edit_is_explained(self) -> None:
        ws = self.workspace({"m.py": "def f():\n    return 1\n"})
        agent = self.agent(ws)
        touched: list[str] = []
        _, status, _ = agent._run_fs({"action": "edit", "path": "m.py", "target": "return 1", "replacement": "return 2"}, touched, [])
        self.assertEqual(status, "succeeded")
        out, status, _ = agent._run_fs({"action": "edit", "path": "m.py", "target": "return 1", "replacement": "return 3"}, touched, [])
        self.assertEqual(status, "failed")
        self.assertIn("already modified this file during this turn", out)
        self.assertIn("2:     return 2", out)

    def test_rem1_the_excerpt_shows_the_changed_lines_with_their_numbers(self) -> None:
        old = "".join(f"line {i}\n" for i in range(1, 31))
        new = old.replace("line 15\n", "LINE FIFTEEN\nand one more\n")
        excerpt = _changed_excerpt(old, new)
        self.assertTrue(excerpt.startswith("Lines 13-18 now read:"))
        self.assertIn("15: LINE FIFTEEN", excerpt)
        self.assertIn("16: and one more", excerpt)
        self.assertNotIn("12: ", excerpt)
        self.assertEqual(_changed_excerpt("a\n", ""), "")
        long_new = old.replace("line 5\n", "".join(f"new {i}\n" for i in range(40)))
        self.assertTrue(_changed_excerpt(old, long_new).endswith("..."))

    # ------------------------------------------------------------------ remark 2: tolerant line numbers
    def test_rem2_edit_with_a_line_number_and_no_target_replaces_that_line(self) -> None:
        ws = self.workspace({"m.py": "def f():\n    return 1\n\n\ndef g():\n    return 5\n"})
        agent = self.agent(ws)
        out, status, mutated = agent._run_fs({"action": "edit", "path": "m.py", "start_line": 2, "replacement": "    return 2"}, [], [])
        self.assertEqual((status, mutated), ("succeeded", True))
        self.assertIn("Lines 2-2 replaced", out)
        self.assertEqual((ws.root / "m.py").read_text(encoding="utf-8"), "def f():\n    return 2\n\n\ndef g():\n    return 5\n")

    def test_rem2_replace_lines_with_one_line_number_touches_one_line(self) -> None:
        ws = self.workspace({"m.py": "a = 1\nb = 2\nc = 3\n"})
        agent = self.agent(ws)
        out, status, _ = agent._run_fs({"action": "replace_lines", "path": "m.py", "start_line": 2, "replacement": "b = 20"}, [], [])
        self.assertEqual(status, "succeeded")
        self.assertEqual((ws.root / "m.py").read_text(encoding="utf-8"), "a = 1\nb = 20\nc = 3\n")
        self.assertIn("2: b = 20", out)
        _, status, _ = agent._run_fs({"action": "replace_lines", "path": "m.py", "replacement": "x"}, [], [])
        self.assertEqual(status, "failed")

    def test_rem2_edit_without_target_and_without_line_number_is_still_refused(self) -> None:
        ws = self.workspace({"m.py": "a = 1\nb = 2\n"})
        agent = self.agent(ws)
        out, status, mutated = agent._run_fs({"action": "edit", "path": "m.py", "replacement": "z = 0\n"}, [], [])
        self.assertEqual((status, mutated), ("failed", False))
        self.assertIn("`target` is required", out)
        self.assertEqual((ws.root / "m.py").read_text(encoding="utf-8"), "a = 1\nb = 2\n")

    # ------------------------------------------------------------------ remark 3: ending on a failing check
    def test_rem3_stopping_on_a_failing_check_is_nudged_once_and_not_called_verified(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=FAILING_CHECK)]),
             LLMResponse(content="Let's proceed with the fix."),
             LLMResponse(content="I could not fix it."),
             LLMResponse(content="never reached")],
            "Fix the failing tests",
        )
        self.assertIn("[CHECK_FAILING]", self.last_message(provider.prompts[2]))
        self.assertEqual(len(provider.prompts), 3)  # a single reminder, then the turn ends
        self.assertEqual(result.reply, "I could not fix it.")
        self.assertFalse(result.verified)
        self.assertEqual(result.failing_check, FAILING_CHECK)
        self.assertEqual(result.unverified_files, [])

    def test_rem3_a_report_only_request_is_not_pushed_towards_a_fix(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=FAILING_CHECK)]),
             LLMResponse(content="The module is missing: the test run fails."),
             LLMResponse(content="never reached")],
            "Run the tests and tell me what fails. Do not edit any file.",
        )
        self.assertEqual(len(provider.prompts), 2)
        self.assertFalse(any("[CHECK_FAILING]" in p for p in provider.prompts))
        self.assertEqual(result.failing_check, FAILING_CHECK)
        self.assertFalse(result.verified)  # says what state the workspace is in, not whether the model obeyed

    def test_rem3_a_check_that_failed_before_the_last_edit_asks_to_run_it_again(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        ws.cfg.verify.final_check = False  # R6 runs the check itself by default: this is the model-asked path
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c0", "plan", steps=["edit", "check"], verify_command=FAILING_CHECK)]),
             LLMResponse(tool_calls=[call("c1", "exec", command=FAILING_CHECK)]),
             LLMResponse(tool_calls=[call("c2", "fs", action="edit", path="m.py", target="x = 1", replacement="x = 2")]),
             LLMResponse(content="Done."),
             LLMResponse(content="Done.")],
            "Fix m.py and run the tests",
        )
        self.assertTrue(any("[VERIFY_REQUIRED]" in p for p in provider.prompts))
        self.assertFalse(any("[CHECK_FAILING]" in p for p in provider.prompts))
        self.assertEqual(result.failing_check, FAILING_CHECK)  # R6: an edit does not close a check; a passing run does
        self.assertEqual(result.unverified_files, ["m.py"])

    def test_rem3_only_a_passing_run_of_the_same_check_clears_it(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n", "test_ok.py": "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n"})
        passing = f"{sys.executable} -m unittest test_ok.py"
        result, _ = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=FAILING_CHECK)]),
             LLMResponse(tool_calls=[call("c2", "exec", command=passing)]),
             LLMResponse(content="The suite passes.")],
            "Run the tests",
        )
        # R6: another check that passes says nothing about the one that failed.
        self.assertFalse(result.verified)
        self.assertEqual(result.failing_check, FAILING_CHECK)
        ws.cfg.verify.strict = False  # the behaviour up to R5, kept behind a setting
        result, _ = ws.run(
            [LLMResponse(tool_calls=[call("c1", "exec", command=FAILING_CHECK)]),
             LLMResponse(tool_calls=[call("c2", "exec", command=passing)]),
             LLMResponse(content="The suite passes.")],
            "Run the tests",
        )
        self.assertTrue(result.verified)
        self.assertEqual(result.failing_check, "")


class LessonJson(LLMProvider):
    """Answers the lesson-extraction prompt with a rule flagged critical by the model itself."""

    name = "mock"
    model = "mock"

    def chat(self, messages, tools=None, json_mode=False, temperature=0.1):  # type: ignore[no-untyped-def]
        return LLMResponse(
            content=json.dumps({"theme": "billing", "title": "Rounding", "signature": "AssertionError: 0.1",
                                "cause": "float arithmetic", "fix": "Decimal", "prevention": "ALWAYS-USE-DECIMAL",
                                "critical": True}),
            tokens_in=1, tokens_out=1,
        )


class MemoryRemarks(SecondPassBase):
    # ------------------------------------------------------------------ remark 5: `critical` set by the model
    def learn(self, ws: Workspace, **kwargs: bool) -> tuple[object, bool]:
        manager = ThemeMemoryManager()
        with SpiderDB(ws.paths.db_file) as db:
            err, promoted, _, _ = manager.auto_learn_from_resolution(
                paths=ws.paths, db=db, provider=LessonJson(),
                open_error={"command": "python3 -m unittest", "output": "AssertionError: 0.1", "exit_code": 1},
                resolution_context="switched to Decimal", active_themes=["billing"], **kwargs,
            )
        return err, promoted

    def test_rem5_a_rule_the_model_calls_critical_is_not_promoted_on_the_first_incident(self) -> None:
        ws = self.workspace({})
        err, promoted = self.learn(ws)
        self.assertIsNotNone(err)
        self.assertFalse(promoted)
        self.assertNotEqual(getattr(err, "status", ""), "promoted")

    def test_rem5_the_old_behaviour_is_an_explicit_setting(self) -> None:
        ws = self.workspace({})
        _, promoted = self.learn(ws, trust_model_critical=True)
        self.assertTrue(promoted)
        self.assertFalse(ws.cfg.budgets.trust_model_critical)  # off unless the user turns it on


class HardeningRemarks(SecondPassBase):
    # ------------------------------------------------------------------ remark 9: tool hidden by the sandbox
    def test_rem9_a_tool_hidden_by_the_sandbox_is_named(self) -> None:
        agent = self.agent(self.workspace({}))
        home_tool = str(Path.home() / "tools" / "bin" / "mytool")
        with mock.patch("spider_harness.agent.shutil.which", return_value=home_tool):
            hint = agent._hidden_by_sandbox("mytool --version", "bash: line 1: mytool: command not found")
            dash = agent._hidden_by_sandbox("x=1 mytool", "sh: 1: mytool: not found")
        self.assertIn("[SANDBOX] `mytool` is installed at", hint)
        self.assertIn("sandbox_ro_paths", hint)
        self.assertIn("`mytool`", dash)
        with mock.patch("spider_harness.agent.shutil.which", return_value="/usr/bin/mytool"):
            self.assertEqual(agent._hidden_by_sandbox("mytool", "bash: line 1: mytool: command not found"), "")
        with mock.patch("spider_harness.agent.shutil.which", return_value=None):
            self.assertEqual(agent._hidden_by_sandbox("mytool", "bash: line 1: mytool: command not found"), "")

    # ------------------------------------------------------------------ remark 10: the checked address is the one used
    PUBLIC = "93.184.216.34"

    def test_rem10_the_connection_goes_to_the_address_that_was_checked(self) -> None:
        seen: list[tuple[str, int]] = []

        def fake_connect(address, *args, **kwargs):  # type: ignore[no-untyped-def]
            seen.append(address)
            raise OSError("stopped by the test")

        for conn_class, port in ((web_search._PinnedHTTPConnection, 80), (web_search._PinnedHTTPSConnection, 443)):
            conn = conn_class("example.test", port, timeout=1, resolver=lambda host, p: [self.PUBLIC])
            with mock.patch.object(web_search.socket, "create_connection", fake_connect):
                with self.assertRaises(OSError):
                    conn.connect()
        self.assertEqual(seen, [(self.PUBLIC, 80), (self.PUBLIC, 443)])  # never the host name

    def test_rem10_a_second_dns_answer_cannot_bring_in_a_private_address(self) -> None:
        answers = [[self.PUBLIC], ["127.0.0.1"]]
        resolver = lambda host, port: answers.pop(0)  # noqa: E731
        self.assertEqual(web_search._validate_remote_url("http://rebind.test/x", resolver=resolver), "http://rebind.test/x")
        conn = web_search._PinnedHTTPConnection("rebind.test", 80, timeout=1, resolver=resolver)
        with mock.patch.object(web_search.socket, "create_connection") as connect:
            with self.assertRaises(web_search.WebToolError):
                conn.connect()
        connect.assert_not_called()

    def test_rem10_a_redirect_is_checked_with_the_injected_resolver(self) -> None:
        table = {"public.test": [self.PUBLIC], "internal.test": ["10.0.0.5"]}
        handler = web_search._ValidatingRedirectHandler(resolver=lambda host, port: table[host])
        req = urllib.request.Request("http://public.test/start")
        ok = handler.redirect_request(req, None, 302, "Found", {}, "http://public.test/next")
        self.assertEqual(ok.full_url, "http://public.test/next")  # the system resolver does not know this name
        with self.assertRaises(web_search.WebToolError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://internal.test/admin")

    def test_rem10_the_default_fetch_of_a_tool_uses_its_resolver(self) -> None:
        ws = self.workspace({})
        with SpiderDB(ws.paths.db_file) as db:
            tool = web_search.WebTool(ws.paths, db, ws.cfg, resolver=lambda host, port: ["192.168.1.10"])
            with self.assertRaises(web_search.WebToolError) as ctx:
                tool.http_fetcher("http://looks-public.test/", 1)
        self.assertIn("192.168.1.10", str(ctx.exception))

    # ------------------------------------------------------------------ remark 11: fs.search cannot hang
    def test_rem11_a_catastrophic_pattern_is_stopped(self) -> None:
        ws = self.workspace({"a.txt": "a" * 60 + "b\n", "m.py": "def f():\n    return 1\n"})
        ws.cfg.budgets.search_timeout_seconds = 1
        agent = self.agent(ws)
        started = time.monotonic()
        out, status, _ = agent._run_fs({"action": "search", "pattern": "(a+)+$"}, [], [])
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(status, "failed")
        self.assertIn("was stopped", out)

    def test_rem11_regular_expressions_and_plain_text_both_work(self) -> None:
        ws = self.workspace({"m.py": "def first(a):\n    return a\n\n\ndef second(b):\n    return b\n"})
        agent = self.agent(ws)
        out, status, _ = agent._run_fs({"action": "search", "pattern": r"^def \w+\(b\)"}, [], [])
        self.assertEqual(status, "succeeded")
        self.assertEqual(out.strip(), "m.py:5: def second(b):")
        plain, status, _ = agent._run_fs({"action": "search", "pattern": "return a"}, [], [])
        self.assertEqual((status, plain.strip()), ("succeeded", "m.py:2: return a"))

    def test_rem11_a_pattern_that_is_not_a_regex_is_searched_as_text(self) -> None:
        ws = self.workspace({"m.py": "def first(a):\n    return a\n"})
        agent = self.agent(ws)
        out, status, _ = agent._run_fs({"action": "search", "pattern": "def first("}, [], [])
        self.assertEqual(status, "succeeded")
        self.assertIn("searched as plain text", out)
        self.assertIn("m.py:1: def first(a):", out)

    # ------------------------------------------------------------------ remark 12: PYTHONPATH
    def test_rem12_pythonpath_is_passed_only_on_request(self) -> None:
        with mock.patch.dict(os.environ, {"PYTHONPATH": "/somewhere/else", "PATH": os.environ.get("PATH", "")}):
            self.assertNotIn("PYTHONPATH", build_child_env())
            self.assertEqual(build_child_env(["PYTHONPATH"])["PYTHONPATH"], "/somewhere/else")

    # ------------------------------------------------------------------ remark 15: schema version
    def test_rem15_a_new_database_carries_the_schema_version(self) -> None:
        ws = self.workspace({})
        with SpiderDB(ws.paths.db_file) as db:
            self.assertEqual(db.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    def test_rem15_a_database_from_before_versions_is_adopted(self) -> None:
        ws = self.workspace({})
        SpiderDB(ws.paths.db_file).close()
        raw = sqlite3.connect(str(ws.paths.db_file))
        raw.execute("PRAGMA user_version = 0")
        raw.commit()
        raw.close()
        with SpiderDB(ws.paths.db_file) as db:
            self.assertEqual(db.conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)

    def test_rem15_a_database_from_a_newer_tool_is_refused_untouched(self) -> None:
        ws = self.workspace({})
        SpiderDB(ws.paths.db_file).close()
        raw = sqlite3.connect(str(ws.paths.db_file))
        raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 5}")
        raw.commit()
        raw.close()
        with self.assertRaises(SchemaTooNewError):
            SpiderDB(ws.paths.db_file)
        raw = sqlite3.connect(str(ws.paths.db_file))
        self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION + 5)
        raw.close()


class SearchRemarks(SecondPassBase):
    # ------------------------------------------------------------------ remark 7: full-text ranking
    def test_rem7_function_words_do_not_reach_the_query(self) -> None:
        query = safe_fts_query("The web tool must refuse a URL that resolves to a private address in tokens.py")
        for word in ("the", "a", "to", "that", "in", "py"):
            self.assertNotIn(f'"{word}"', query)
        for word in ("web", "refuse", "url", "private", "address", "tokens"):
            self.assertIn(f'"{word}"', query)
        self.assertEqual(safe_fts_query("le la les de du"), '"le" OR "la" OR "les" OR "de" OR "du"')  # never empty
        long_request = "please the " + " ".join(f"word{i}" for i in range(20))
        self.assertEqual(safe_fts_query(long_request).count(" OR "), 13)  # 14 content words, not 14 words

    def test_rem7_a_file_that_shares_one_common_word_is_a_weak_hit(self) -> None:
        ws = self.workspace({
            "billing.py": "decimal rounding invoice ledger decimal rounding invoice ledger\n",
            "network.py": "socket retry timeout invoice socket retry timeout\n",
            "other.py": "invoice banner colour layout invoice banner colour layout\n",
        })
        with SpiderDB(ws.paths.db_file) as db:
            SpiderIndexer().sync(ws.paths, db, ws.cfg, provider=None)
            hits = db.search_files("decimal rounding ledger invoice")
            by_path = {h["path"]: h for h in hits}
            self.assertEqual(hits[0]["path"], "billing.py")
            self.assertEqual(by_path["billing.py"]["strength"], 1.0)
            self.assertLess(by_path["network.py"]["strength"], _FTS_STRONG_RATIO)
            pack = ContextPacker().build_context_pack(db, query="decimal rounding ledger invoice", project_root=ws.root)
        self.assertEqual(pack.selected_files[0], "billing.py")


TOOLS = [{"type": "function", "function": {"name": "fs", "description": "files", "parameters": {"type": "object", "properties": {}}}}]


class AnthropicRemarks(SecondPassBase):
    """Remark 14, Anthropic part. Offline: the HTTP call is replaced; the real API is exercised by the
    gateway runs described in AUDIT.md section 11."""

    def provider(self, **overrides: object) -> AnthropicProvider:
        cfg = ProviderConfig(kind="anthropic", model="claude-haiku-5-5", base_url="https://api.anthropic.com/v1",
                             api_key_env="SPIDER_TEST_KEY")
        for key, value in overrides.items():
            setattr(cfg, key, value)
        return AnthropicProvider(cfg)

    def call(self, provider: AnthropicProvider, messages: list[dict], reply: dict | None = None, **kwargs: object):
        sent: list[dict] = []

        def fake_post(url, payload, headers, timeout):  # type: ignore[no-untyped-def]
            sent.append({"url": url, "payload": json.loads(json.dumps(payload)), "headers": dict(headers)})
            return reply or {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                             "usage": {"input_tokens": 10, "output_tokens": 2}}

        with mock.patch.dict(os.environ, {"SPIDER_TEST_KEY": "dummy-not-real"}):
            with mock.patch("spider_harness.llm._http_post_json", fake_post):
                response = provider.chat(messages, **kwargs)
        return response, sent

    def test_rem14_no_sampling_parameter_and_the_current_api_version(self) -> None:
        _, sent = self.call(self.provider(), [{"role": "user", "content": "hi"}], temperature=0.1)
        payload = sent[0]["payload"]
        for forbidden in ("temperature", "top_p", "top_k"):
            self.assertNotIn(forbidden, payload)
        self.assertEqual(sent[0]["headers"]["anthropic-version"], ANTHROPIC_API_VERSION)
        self.assertEqual(ANTHROPIC_API_VERSION, "2026-10-21")
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(payload["max_tokens"], 4096)
        self.assertEqual(default_config().providers["anthropic"].model, "claude-sonnet-5-5")

    def test_rem14_results_of_one_turn_share_one_user_message(self) -> None:
        system, msgs = _anthropic_messages([
            {"role": "system", "content": "rules"},
            {"role": "user", "content": "do it"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "name": "fs", "arguments": {"a": 1}},
                                                               {"id": "t2", "name": "fs", "arguments": "not a dict"}]},
            {"role": "tool", "tool_call_id": "t1", "content": "one"},
            {"role": "tool", "tool_call_id": "t2", "content": ""},
            {"role": "user", "content": "[VERIFY_REQUIRED] run the check"},
        ])
        self.assertEqual(system, "rules")
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])
        self.assertEqual([b["type"] for b in msgs[1]["content"]], ["tool_use", "tool_use"])  # no empty text block
        self.assertEqual(msgs[1]["content"][1]["input"], {})
        self.assertEqual([b["type"] for b in msgs[2]["content"]], ["tool_result", "tool_result", "text"])
        self.assertEqual(msgs[2]["content"][1]["content"], "(no output)")

    def test_rem14_no_empty_message_and_no_trailing_assistant_turn(self) -> None:
        _, msgs = _anthropic_messages([
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": ""},
            {"role": "user", "content": "second"},
            {"role": "assistant", "content": "draft"},
        ])
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])
        self.assertEqual([b["text"] for b in msgs[0]["content"]], ["first", "second"])
        self.assertEqual(msgs[-1]["content"][0]["text"], "Continue.")

    def test_rem14_thinking_blocks_are_dropped_and_cached_tokens_are_counted(self) -> None:
        reply = {"content": [{"type": "thinking", "thinking": "", "signature": "sig"},
                             {"type": "text", "text": "answer"},
                             {"type": "tool_use", "id": "toolu_1", "name": "fs", "input": {"action": "read"}}],
                 "stop_reason": "tool_use",
                 "usage": {"input_tokens": 12, "cache_creation_input_tokens": 300, "cache_read_input_tokens": 5000,
                           "output_tokens": 40}}
        response, _ = self.call(self.provider(), [{"role": "user", "content": "hi"}], reply, tools=TOOLS)
        self.assertEqual(response.content, "answer")
        self.assertEqual([c.name for c in response.tool_calls], ["fs"])
        self.assertEqual(response.tokens_in, 5312)
        self.assertEqual((response.cache_read_tokens, response.cache_write_tokens), (5000, 300))
        self.assertFalse(response.truncated)

    def test_rem14_the_cache_is_marked_in_the_tool_loop_only(self) -> None:
        messages = [{"role": "system", "content": "rules"}, {"role": "user", "content": "context and request"},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "t1", "name": "fs", "arguments": {}}]},
                    {"role": "tool", "tool_call_id": "t1", "content": "result"}]
        _, sent = self.call(self.provider(), messages, tools=TOOLS)
        payload = sent[0]["payload"]
        self.assertEqual(payload["cache_control"], {"type": "ephemeral"})
        self.assertEqual(payload["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(payload["messages"][0]["content"][-1]["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("cache_control", payload["messages"][-1]["content"][-1])
        _, one_shot = self.call(self.provider(), messages[:2], json_mode=True)
        self.assertNotIn("cache_control", one_shot[0]["payload"])
        self.assertIsInstance(one_shot[0]["payload"]["system"], str)
        self.assertTrue(one_shot[0]["payload"]["system"].endswith("Respond strictly with valid JSON."))
        _, off = self.call(self.provider(prompt_cache=False), messages, tools=TOOLS)
        self.assertNotIn("cache_control", json.dumps(off[0]["payload"]))

    def test_rem14_the_way_to_switch_thinking_off_is_found_once(self) -> None:
        provider = self.provider()
        forms: list[object] = []

        def fake_post(url, payload, headers, timeout):  # type: ignore[no-untyped-def]
            forms.append(payload.get("thinking"))
            if payload.get("thinking") == {"type": "disabled"}:
                raise LLMProviderError("HTTP 400 error calling x: thinking.type: `disabled` is not supported")
            return {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "usage": {}}

        with mock.patch.dict(os.environ, {"SPIDER_TEST_KEY": "dummy-not-real"}):
            with mock.patch("spider_harness.llm._http_post_json", fake_post):
                provider.chat([{"role": "user", "content": "a"}])
                provider.chat([{"role": "user", "content": "b"}])
        self.assertEqual(forms, [{"type": "disabled"}, {"type": "between_tools"}, {"type": "between_tools"}])
        _, sent = self.call(self.provider(think=True), [{"role": "user", "content": "a"}])
        self.assertNotIn("thinking", sent[0]["payload"])

    def test_rem14_an_unrelated_400_is_not_retried(self) -> None:
        calls: list[int] = []

        def fake_post(url, payload, headers, timeout):  # type: ignore[no-untyped-def]
            calls.append(1)
            raise LLMProviderError("HTTP 400 error calling x: messages.0: text content blocks must be non-empty")

        with mock.patch.dict(os.environ, {"SPIDER_TEST_KEY": "dummy-not-real"}):
            with mock.patch("spider_harness.llm._http_post_json", fake_post):
                with self.assertRaises(LLMProviderError):
                    self.provider().chat([{"role": "user", "content": "a"}])
        self.assertEqual(len(calls), 1)

    def test_rem14_a_refusal_and_a_cut_reply_are_reported(self) -> None:
        refused = {"content": [{"type": "text", "text": "partial"}, {"type": "tool_use", "id": "t", "name": "fs", "input": {}}],
                   "stop_reason": "refusal", "stop_details": {"category": "cyber"}, "usage": {"input_tokens": 3, "output_tokens": 1}}
        response, _ = self.call(self.provider(), [{"role": "user", "content": "hi"}], refused)
        self.assertIn("[PROVIDER_REFUSAL]", response.content)
        self.assertIn("cyber", response.content)
        self.assertEqual(response.tool_calls, [])
        cut = {"content": [{"type": "text", "text": "half"}], "stop_reason": "max_tokens", "usage": {"input_tokens": 3, "output_tokens": 9}}
        response, _ = self.call(self.provider(), [{"role": "user", "content": "hi"}], cut)
        self.assertTrue(response.truncated)


if __name__ == "__main__":
    unittest.main()
