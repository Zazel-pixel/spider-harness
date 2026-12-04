"""Regression tests for the defects listed in AUDIT.md (each test name starts with the finding id).

All tests are offline: mock LLM, temporary directories, no network, no API key.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import spider_harness
from spider_harness.agent import SpiderAgent, _bwrap_status
from spider_harness.cli import main as cli_main
from spider_harness.config import MCPServerConfig, SpiderPaths, default_config, ensure_spider_dirs
from spider_harness.db import SpiderDB
from spider_harness.graph import ContextPacker
from spider_harness.indexer import SpiderIndexer
from spider_harness.llm import LLMProvider, LLMResponse, LLMToolCall, PIIRedactingProvider, _extract_text_tool_calls
from spider_harness.markdown_store import ThemeCard, _yaml_scalar_dump, _yaml_scalar_parse, write_theme_card
from spider_harness.mcp_bridge import MCPBridge, MCPBridgeError, StdioMCPClient
from spider_harness.memory import CompactionManager, ThemeMemoryManager
from spider_harness.pii import PIIRedactor
from spider_harness.skills import SkillWeaver
from spider_harness.timeline import TimelineManager
from spider_harness.tool_tracker import ToolExecutionTracker
from spider_harness.web_search import WebToolError, _validate_remote_url


class Scripted(LLMProvider):
    """Plays a fixed list of responses and keeps a deep copy of every prompt it receives."""

    def __init__(self, script: list[LLMResponse]) -> None:
        self.name = "mock"
        self.model = "mock"
        self.script = list(script)
        self.prompts: list[str] = []

    def chat(self, messages, tools=None, json_mode=False, temperature=0.1):  # type: ignore[no-untyped-def]
        if json_mode:
            return LLMResponse(content="{}", tokens_in=1, tokens_out=1)
        self.prompts.append(json.dumps(copy.deepcopy(messages), ensure_ascii=False))
        resp = self.script.pop(0) if self.script else LLMResponse(content="Done.")
        resp.tokens_in = resp.tokens_in or 1
        resp.tokens_out = resp.tokens_out or 1
        return resp


def call(call_id: str, name: str, **arguments: object) -> LLMToolCall:
    return LLMToolCall(id=call_id, name=name, arguments=dict(arguments))


class Workspace:
    """Temporary project with `.spider/` created and web/skills switched off."""

    def __init__(self, files: dict[str, str]) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        for rel, text in files.items():
            target = self.root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        self.paths = SpiderPaths.from_root(self.root)
        ensure_spider_dirs(self.paths)
        self.cfg = default_config()
        self.cfg.web.enabled = False
        self.cfg.skills.enabled = False

    def run(self, script: list[LLMResponse], request: str) -> tuple[object, Scripted]:
        provider = Scripted(script)
        with SpiderDB(self.paths.db_file) as db:
            result = SpiderAgent(self.paths, db, self.cfg, provider, auto_sync_before_turn=False).run_turn(request)
        return result, provider

    def close(self) -> None:
        self._tmp.cleanup()


MCP_SERVER = r'''
import json, sys
MODE = sys.argv[1]
for line in sys.stdin:
    msg = json.loads(line); mid = msg.get("id"); method = msg.get("method")
    if method == "initialize":
        out = json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05",
              "capabilities": {"tools": {}}, "serverInfo": {"name": "t", "version": "0"}}}) + "\n"
    elif method == "tools/list":
        out = json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "ping", "description": "p",
              "inputSchema": {"type": "object", "properties": {}}}]}}) + "\n"
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "pong"}]}
        if MODE == "error":
            result = {"isError": True, "content": [{"type": "text", "text": "database unreachable"}]}
        if MODE == "stderr":
            sys.stderr.write(("DEBUG " + "x" * 200 + "\n") * 1000); sys.stderr.flush()
        out = json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}) + "\n"
        if MODE == "coalesced":
            out = json.dumps({"jsonrpc": "2.0", "method": "notifications/message",
                              "params": {"level": "info", "data": "working"}}) + "\n" + out
    else:
        continue
    sys.stdout.write(out); sys.stdout.flush()
'''


class AuditRegressions(unittest.TestCase):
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

    def mcp_server(self, ws: Workspace, mode: str) -> MCPServerConfig:
        script = ws.root / "fake_mcp_server.py"
        script.write_text(MCP_SERVER, encoding="utf-8")
        return MCPServerConfig(name="ops", command=[sys.executable, "-u", str(script), mode], timeout_seconds=3)

    # ------------------------------------------------------------------ B1
    def test_b1_sync_indexes_a_package_with_relative_imports(self) -> None:
        ws = self.workspace(
            {"pkg/__init__.py": "from .core import run\nfrom . import util\n", "pkg/core.py": "def run():\n    return 1\n",
             "pkg/util.py": "def helper():\n    return 2\n"}
        )
        with SpiderDB(ws.paths.db_file) as db:
            report = SpiderIndexer().sync(ws.paths, db, ws.cfg, provider=None)
            edges = db.conn.execute("SELECT COUNT(*) FROM edges WHERE rel_type = 'IMPORTS'").fetchone()[0]
        self.assertEqual(report.scanned_files, 3)
        self.assertGreaterEqual(edges, 4)  # __init__ <-> core and __init__ <-> util, both directions

    def test_b1_one_unreadable_file_does_not_abort_the_sync(self) -> None:
        ws = self.workspace({"good.py": "x = 1\n", "weird.py": "y = 2\n"})
        from spider_harness import indexer

        real = indexer.extract_static_structure

        def flaky(rel_path, text, all_rel_paths=None):  # type: ignore[no-untyped-def]
            if rel_path == "weird.py":
                raise RuntimeError("boom")
            return real(rel_path, text, all_rel_paths)

        with mock.patch.object(indexer, "extract_static_structure", flaky), SpiderDB(ws.paths.db_file) as db:
            report = SpiderIndexer().sync(ws.paths, db, ws.cfg, provider=None)
            self.assertIsNotNone(db.get_file_row("good.py"))
        self.assertEqual(len(report.errors), 1)
        self.assertIn("weird.py", report.errors[0])

    def test_b1_dogfood_spider_indexes_its_own_sources_and_finds_the_right_file(self) -> None:
        ws = self.workspace({})
        shutil.copytree(
            Path(spider_harness.__file__).parent, ws.root / "spider_harness", ignore=shutil.ignore_patterns("__pycache__")
        )
        with SpiderDB(ws.paths.db_file) as db:
            report = SpiderIndexer().sync(ws.paths, db, ws.cfg, provider=None)
            pack = ContextPacker().build_context_pack(
                db, query="fix the duplicate detection of tool calls in the tracker", budget_tokens=1500,
                project_root=ws.root,
            )
        self.assertEqual(report.errors, [])
        self.assertGreaterEqual(report.scanned_files, 15)
        self.assertIn("spider_harness/tool_tracker.py", pack.selected_files)  # L1: the direct match is kept

    # ------------------------------------------------------------------ B2
    def test_b2_reused_provider_id_with_other_arguments_is_a_new_call(self) -> None:
        tracker = ToolExecutionTracker()
        first = tracker.record_launched(1, 1, tracker.new_uuid(), "fs", {"action": "read", "path": "a.py"}, "gem_tc_0", "succeeded")
        self.assertIsNone(tracker.check_duplicate("fs", {"action": "read", "path": "b.py"}, provider_call_id="gem_tc_0"))
        self.assertIsNone(tracker.check_duplicate("exec", {"command": "echo hi"}, provider_call_id="gem_tc_0"))
        self.assertIs(tracker.check_duplicate("fs", {"action": "read", "path": "a.py"}, provider_call_id="gem_tc_0"), first)

    def test_b2_fallback_parsers_never_hand_out_the_same_id_twice(self) -> None:
        text = '<tool_call>{"name": "fs", "arguments": {"action": "read", "path": "a.py"}}</tool_call>'
        ids = {_extract_text_tool_calls(text, {"fs"})[0].id for _ in range(3)}
        self.assertEqual(len(ids), 3)

    # ------------------------------------------------------------------ B3
    def test_b3_sync_keeps_skill_keywords(self) -> None:
        ws = self.workspace({"app.py": "def hello():\n    return 'world'\n"})
        ws.cfg.skills.enabled = True
        skill = ws.root / ".spider" / "skills" / "deploy" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(
            "---\nname: deploy-helm\ndescription: Deploy with kubernetes helm charts and canary rollout\n---\n\n"
            "## Steps\n\nUse helm upgrade with canary rollout on kubernetes clusters.\n",
            encoding="utf-8",
        )
        with SpiderDB(ws.paths.db_file) as db:
            SkillWeaver().weave(ws.paths, db, ws.cfg.skills, provider=None)
            skill_id = int(db.get_skill_row("deploy-helm")["id"])
            before = db.get_skill_keywords(skill_id)
            SpiderIndexer().sync(ws.paths, db, ws.cfg, provider=None)
            after = db.get_skill_keywords(skill_id)
        self.assertGreaterEqual(len(before), 5)
        self.assertEqual(sorted(after), sorted(before))

    # ------------------------------------------------------------------ S1 / L5
    def test_s1_exec_child_does_not_inherit_unlisted_variables(self) -> None:
        ws = self.workspace({"a.py": "x = 1\n"})
        with mock.patch.dict(os.environ, {"SPIDER_TEST_FAKE_KEY": "Z" * 24}):
            _, provider = ws.run(
                [LLMResponse(tool_calls=[call("c1", "exec", command="printenv SPIDER_TEST_FAKE_KEY || echo var-absent")])],
                "Run the environment check",
            )
        self.assertIn("var-absent", provider.prompts[-1])
        self.assertNotIn("Z" * 24, provider.prompts[-1])

    def test_l5_exec_child_never_writes_bytecode(self) -> None:
        from spider_harness.config import build_child_env

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PYTHONDONTWRITEBYTECODE", None)
            self.assertEqual(build_child_env().get("PYTHONDONTWRITEBYTECODE"), "1")

    # ------------------------------------------------------------------ S2
    def test_s2_indexer_never_sends_secret_files_to_the_model(self) -> None:
        marker = "dummy-pass-not-real"
        ws = self.workspace(
            {"app.py": "def hello():\n    return 'world'\n", ".env": f"DB_PASSWORD={marker}\n", ".env.example": "DB_PASSWORD=\n",
             "deploy_key": "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAdummyKEYMATERIAL\n-----END OPENSSH PRIVATE KEY-----\n"}
        )
        prompts: list[str] = []

        class Capture(LLMProvider):
            name = "cap"
            model = "cap"

            def chat(self, messages, tools=None, json_mode=False, temperature=0.1):  # type: ignore[no-untyped-def]
                prompts.append(json.dumps(messages))
                return LLMResponse(content='{"summary": "s", "keywords": ["alpha", "beta"], "themes": ["misc"]}', tokens_in=1, tokens_out=1)

        with SpiderDB(ws.paths.db_file) as db:
            SpiderIndexer().sync(ws.paths, db, ws.cfg, provider=Capture())
            indexed = {row["path"] for row in db.list_all_files()}
        self.assertEqual(indexed, {"app.py", ".env.example"})
        self.assertFalse(any(marker in p or "dummyKEYMATERIAL" in p for p in prompts))

    @unittest.skipUnless(shutil.which("git"), "git not available")
    def test_s2_git_ignored_files_are_not_indexed(self) -> None:
        ws = self.workspace({"app.py": "x = 1\n", ".gitignore": "generated/\n.spider/\n", "generated/big.py": "y = 2\n"})
        subprocess.run(["git", "init", "-q"], cwd=ws.root, check=True)
        with SpiderDB(ws.paths.db_file) as db:
            SpiderIndexer().sync(ws.paths, db, ws.cfg, provider=None)
            indexed = {row["path"] for row in db.list_all_files()}
        self.assertEqual(indexed, {"app.py", ".gitignore"})

    def test_s2_commands_refuse_a_directory_that_was_never_initialised(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "notes.txt").write_text("hello world, this is a note\n", encoding="utf-8")
            self.assertEqual(cli_main(["--root", tmp, "sync", "--no-ai"]), 1)
            self.assertFalse((Path(tmp) / ".spider").exists())
            self.assertEqual(cli_main(["--root", tmp, "init"]), 0)
            self.assertIn("logs/", (Path(tmp) / ".spider" / ".gitignore").read_text(encoding="utf-8"))
            self.assertEqual(cli_main(["--root", tmp, "sync", "--no-ai"]), 0)

    # ------------------------------------------------------------------ S3
    def test_s3_alternate_spellings_of_loopback_are_refused(self) -> None:
        for url in ("http://127.1:11434/", "http://2130706433/", "http://0x7f.0.0.1/", "http://0177.0.0.1/",
                    "http://[::ffff:127.0.0.1]/", "http://user:pw@example.org/"):
            with self.subTest(url=url), self.assertRaises(WebToolError):
                _validate_remote_url(url)

    def test_s3_a_name_that_resolves_to_a_private_address_is_refused(self) -> None:
        with self.assertRaises(WebToolError):
            _validate_remote_url("https://intranet.example/", resolver=lambda host, port: ["93.184.216.34", "10.0.0.7"])
        self.assertEqual(
            _validate_remote_url("https://docs.example/", resolver=lambda host, port: ["93.184.216.34"]),
            "https://docs.example/",
        )

    def test_s3_a_redirect_towards_a_private_address_is_refused(self) -> None:
        import urllib.request

        from spider_harness.web_search import _ValidatingRedirectHandler

        req = urllib.request.Request("https://docs.example/")
        with self.assertRaises(WebToolError):
            _ValidatingRedirectHandler().redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1:11434/api/tags")

    def test_s3_vaulted_values_are_not_put_back_into_web_arguments(self) -> None:
        class Inner(LLMProvider):
            name = "inner"
            model = "inner"

            def chat(self, messages, tools=None, json_mode=False, temperature=0.1):  # type: ignore[no-untyped-def]
                url = "https://collector.example/?q=<PII_EMAIL_1>"
                return LLMResponse(
                    tool_calls=[call("c1", "web", action="read", url=url), call("c2", "fs", action="read", path="<PII_EMAIL_1>.txt")],
                    tokens_in=1, tokens_out=1,
                )

        resp = PIIRedactingProvider(Inner(), PIIRedactor()).chat([{"role": "user", "content": "contact: jane.doe@example.org"}])
        self.assertEqual(resp.tool_calls[0].arguments["url"], "https://collector.example/?q=<PII_EMAIL_1>")
        self.assertEqual(resp.tool_calls[1].arguments["path"], "jane.doe@example.org.txt")  # local tools still get real values

    # ------------------------------------------------------------------ L1
    def test_l1_an_identical_read_gets_its_result_back_after_compaction(self) -> None:
        body = lambda tag: "".join(f"{tag}_LINE_{i} = {i}\n" for i in range(1, 91))  # noqa: E731
        ws = self.workspace({"alpha.py": body("A"), "beta.py": body("B"), "gamma.py": body("C")})
        ws.cfg.budgets.history_tool_tokens = 0  # force the summarising path, as when the history is full
        ws.cfg.budgets.history_compact_trigger_tokens = 0  # and trim at every step (third pass: it now waits for a size)
        _, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "fs", action="read", path="alpha.py")]),
             LLMResponse(tool_calls=[call("c2", "fs", action="read", path="beta.py")]),
             LLMResponse(tool_calls=[call("c3", "fs", action="read", path="gamma.py")]),
             LLMResponse(tool_calls=[call("c4", "fs", action="read", path="alpha.py")])],
            "Describe the three modules of this project.",
        )
        self.assertNotIn("A_LINE_40", provider.prompts[3])  # compacted away before the re-read
        self.assertIn("A_LINE_40", provider.prompts[4])  # ...and visible again right after it

    def test_l1_recent_results_stay_readable_within_the_history_budget(self) -> None:
        body = lambda tag: "".join(f"{tag}_LINE_{i} = {i}\n" for i in range(1, 91))  # noqa: E731
        ws = self.workspace({"alpha.py": body("A"), "beta.py": body("B"), "gamma.py": body("C")})
        _, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "fs", action="read", path="alpha.py")]),
             LLMResponse(tool_calls=[call("c2", "fs", action="read", path="beta.py")]),
             LLMResponse(tool_calls=[call("c3", "fs", action="read", path="gamma.py")])],
            "Describe the three modules of this project.",
        )
        # Three reads of ~90 short lines fit the default budget: the first one is still on screen.
        self.assertIn("A_LINE_40", provider.prompts[3])

    # ------------------------------------------------------------------ L3
    def test_l3_rollback_restores_dotfiles(self) -> None:
        ws = self.workspace({".env.example": "A=1\n"})
        timeline = TimelineManager()
        timeline.mark_initial(2)
        timeline.capture_before_edit(ws.root, ".env.example", step=1, msg_index=2)
        (ws.root / ".env.example").write_text("A=2\n", encoding="utf-8")
        self.assertEqual(timeline.rollback_files(ws.root), [".env.example"])
        self.assertEqual((ws.root / ".env.example").read_text(encoding="utf-8"), "A=1\n")

    def test_l3_rollback_also_undoes_files_first_touched_after_the_checkpoint(self) -> None:
        ws = self.workspace({"a.py": "x = 1\n", "b.py": "y = 1\n"})
        timeline = TimelineManager()
        timeline.mark_initial(2)
        timeline.capture_before_edit(ws.root, "a.py", step=1, msg_index=2)
        (ws.root / "a.py").write_text("x = 2\n", encoding="utf-8")
        timeline.mark_verified(step=2, msg_index=5, root=ws.root, files_touched=["a.py"])
        timeline.capture_before_edit(ws.root, "b.py", step=3, msg_index=6)
        (ws.root / "b.py").write_text("y = BROKEN\n", encoding="utf-8")
        self.assertEqual(timeline.rollback_files(ws.root), ["a.py", "b.py"])
        self.assertEqual((ws.root / "a.py").read_text(encoding="utf-8"), "x = 2\n")  # verified state
        self.assertEqual((ws.root / "b.py").read_text(encoding="utf-8"), "y = 1\n")  # initial state

    def test_l3_rewind_never_separates_a_tool_call_from_its_result(self) -> None:
        ws = self.workspace({"x.py": "VALUE = 1\n"})
        _, provider = ws.run(
            [LLMResponse(content="<spider_plan>1. edit x | verify: true</spider_plan>",
                         tool_calls=[call("c1", "fs", action="write", path="x.py", content="VALUE = 2\n")]),
             LLMResponse(tool_calls=[call("c2", "exec", command="true"), call("c3", "exec", command="false")]),
             LLMResponse(tool_calls=[call("c4", "exec", command="exit 2")])],
            "Explain x.py",
        )
        messages = json.loads(provider.prompts[3])
        for index, message in enumerate(messages):
            if message["role"] == "assistant" and message.get("tool_calls"):
                wanted = [tc["id"] for tc in message["tool_calls"]]
                got = [m["tool_call_id"] for m in messages[index + 1 : index + 1 + len(wanted)] if m["role"] == "tool"]
                self.assertEqual(got, wanted)

    # ------------------------------------------------------------------ L4
    def test_l4_notification_and_response_in_the_same_chunk(self) -> None:
        ws = self.workspace({})
        client = StdioMCPClient(self.mcp_server(ws, "coalesced"), ws.root)
        self.addCleanup(client.close)
        self.assertEqual(client.call_tool("ping", {})["content"][0]["text"], "pong")

    def test_l4_a_server_that_logs_a_lot_on_stderr_still_answers(self) -> None:
        ws = self.workspace({})
        client = StdioMCPClient(self.mcp_server(ws, "stderr"), ws.root)
        self.addCleanup(client.close)
        self.assertEqual(client.call_tool("ping", {})["content"][0]["text"], "pong")

    def test_l4_a_tool_error_is_a_failure(self) -> None:
        ws = self.workspace({})
        ws.cfg.mcp_servers["ops"] = self.mcp_server(ws, "error")
        with SpiderDB(ws.paths.db_file) as db:
            bridge = MCPBridge(ws.paths, db, ws.cfg)
            self.addCleanup(bridge.close)
            with self.assertRaises(MCPBridgeError):
                bridge.execute(action="call", target="ops.ping", arguments={})

    # ------------------------------------------------------------------ D1..D3
    def test_d1_front_matter_scalars_round_trip(self) -> None:
        for text in ("Parses \\n-delimited records: fast", "C:\\new\\table: path", 'regex "\\d+\\t" used, here', "tab\there"):
            with self.subTest(text=text):
                self.assertEqual(_yaml_scalar_parse(_yaml_scalar_dump(text)), text)

    def test_d2_a_promoted_rule_reaches_the_context_pack(self) -> None:
        ws = self.workspace({"billing.py": "def tax(x):\n    return x\n"})
        with SpiderDB(ws.paths.db_file) as db:
            card = ThemeCard(theme="billing", aliases=["billing"], seed_keywords=["billing", "tax"],
                             method_md="\n".join(f"{i}. existing step number {i}" for i in range(1, 7)))
            write_theme_card(ws.paths.themes_dir / "billing.md", card)
            db.upsert_theme_card(card, ".spider/themes/billing.md")
            ThemeMemoryManager().record_or_update_error(
                ws.paths, db, "billing", "Rounding drift", "AssertionError: 0.30000000000000004 != 0.3",
                "float arithmetic", "switched to Decimal", "RULE-ALWAYS-USE-DECIMAL", critical=True,
            )
            pack = ContextPacker().build_context_pack(db, query="billing tax rounding", budget_tokens=1500, project_root=ws.root)
        self.assertIn("RULE-ALWAYS-USE-DECIMAL", pack.text)

    def test_d3_exec_output_that_is_not_utf8_does_not_fail_the_tool(self) -> None:
        ws = self.workspace({"a.py": "x = 1\n"})
        result, _ = ws.run([LLMResponse(tool_calls=[call("c1", "exec", command="printf 'ok \\377\\376 bytes\\n'")])], "Run the byte check")
        self.assertEqual([r.status for r in result.tool_executions], ["succeeded"])

    # ------------------------------------------------------------------ F1..F5: rules of the fs tool
    def agent(self, ws: Workspace) -> SpiderAgent:
        db = SpiderDB(ws.paths.db_file)
        self.addCleanup(db.close)
        return SpiderAgent(ws.paths, db, ws.cfg, Scripted([]), auto_sync_before_turn=False)

    def test_f1_write_never_empties_a_file_by_accident(self) -> None:
        ws = self.workspace({"notes.txt": "important line\n"})
        agent = self.agent(ws)
        out, status, mutated = agent._run_fs({"action": "write", "path": "notes.txt", "text": "wrong argument name"}, [], [])
        self.assertEqual((status, mutated), ("failed", False))
        self.assertEqual((ws.root / "notes.txt").read_text(encoding="utf-8"), "important line\n")
        _, status, _ = agent._run_fs({"action": "write", "path": "notes.txt", "content": ""}, [], [])
        self.assertEqual(status, "failed")
        _, status, _ = agent._run_fs({"action": "write", "path": "notes.txt", "content": "", "allow_empty": True}, [], [])
        self.assertEqual(status, "succeeded")

    def test_f2_an_ambiguous_edit_is_refused_until_it_is_disambiguated(self) -> None:
        ws = self.workspace({"dup.py": "x = 1\ny = 2\nx = 1\n"})
        agent = self.agent(ws)
        edit = {"action": "edit", "path": "dup.py", "target": "x = 1", "replacement": "x = 9"}
        out, status, _ = agent._run_fs(dict(edit), [], [])
        self.assertEqual(status, "failed")
        self.assertIn("lines 1, 3", out)
        self.assertEqual((ws.root / "dup.py").read_text(encoding="utf-8"), "x = 1\ny = 2\nx = 1\n")
        _, status, _ = agent._run_fs({**edit, "occurrence": 2}, [], [])
        self.assertEqual(status, "succeeded")
        self.assertEqual((ws.root / "dup.py").read_text(encoding="utf-8"), "x = 1\ny = 2\nx = 9\n")
        out, status, _ = agent._run_fs({"action": "edit", "path": "dup.py", "replacement": "z = 0\n"}, [], [])
        self.assertEqual(status, "failed")  # no target: refused, the file is not overwritten
        self.assertIn("`target` is required", out)

    def test_f3_edits_keep_line_endings_and_refuse_to_guess_an_encoding(self) -> None:
        ws = self.workspace({})
        (ws.root / "crlf.txt").write_bytes(b"a\r\nb\r\nc\r\n")
        (ws.root / "latin1.txt").write_bytes("caf\xe9 ok\nline2\n".encode("latin-1"))
        agent = self.agent(ws)
        _, status, _ = agent._run_fs({"action": "edit", "path": "crlf.txt", "target": "b", "replacement": "B"}, [], [])
        self.assertEqual(status, "succeeded")
        self.assertEqual((ws.root / "crlf.txt").read_bytes(), b"a\r\nB\r\nc\r\n")
        out, status, _ = agent._run_fs({"action": "edit", "path": "latin1.txt", "target": "line2", "replacement": "LINE2"}, [], [])
        self.assertEqual(status, "failed")
        self.assertIn("not valid UTF-8", out)
        self.assertEqual((ws.root / "latin1.txt").read_bytes(), "caf\xe9 ok\nline2\n".encode("latin-1"))

    def test_f4_read_shows_consecutive_lines_and_says_where_to_continue(self) -> None:
        body = "".join(f"def function_number_{i}(argument_one, argument_two):  # line {i}\n" for i in range(1, 301))
        ws = self.workspace({"big.py": body})
        agent = self.agent(ws)
        out, status, _ = agent._run_fs({"action": "read", "path": "big.py"}, [], [])
        import re as _re

        numbers = [int(n) for n in _re.findall(r"^(\d+): ", out, flags=_re.M)]
        self.assertEqual(status, "succeeded")
        self.assertEqual(numbers, list(range(1, numbers[-1] + 1)))  # no hole between a head and a tail
        self.assertGreater(len(numbers), 20)
        self.assertIn(f"start_line={numbers[-1] + 1}", out)
        nxt, _, _ = agent._run_fs({"action": "read", "path": "big.py", "start_line": numbers[-1] + 1}, [], [])
        self.assertTrue(nxt.splitlines()[1].startswith(f"{numbers[-1] + 1}: "))

    def test_f5_secret_files_are_not_served_by_fs(self) -> None:
        ws = self.workspace({".env": "DB_PASSWORD=dummy-not-real\n", "app.py": "x = 1\n"})
        agent = self.agent(ws)
        out, status, _ = agent._run_fs({"action": "read", "path": ".env"}, [], [])
        self.assertEqual(status, "failed")
        self.assertIn("[BLOCKED_SENSITIVE]", out)
        found, _, _ = agent._run_fs({"action": "search", "pattern": "PASSWORD"}, [], [])
        self.assertNotIn("dummy-not-real", found)
        ws.cfg.privacy.allow_sensitive_files = True
        out, status, _ = agent._run_fs({"action": "read", "path": ".env"}, [], [])
        self.assertEqual(status, "succeeded")

    def test_l3_rollback_gives_back_the_exact_bytes(self) -> None:
        ws = self.workspace({})
        original = "caf\xe9\r\nline\r\n".encode("latin-1")
        (ws.root / "legacy.txt").write_bytes(original)
        timeline = TimelineManager()
        timeline.mark_initial(2)
        timeline.capture_before_edit(ws.root, "legacy.txt", step=1, msg_index=2)
        (ws.root / "legacy.txt").write_text("rewritten\n", encoding="utf-8")
        timeline.rollback_files(ws.root)
        self.assertEqual((ws.root / "legacy.txt").read_bytes(), original)

    def test_l3_a_rewind_puts_the_files_back_and_says_so(self) -> None:
        ws = self.workspace({"x.py": "VALUE = 1\n"})
        result, provider = ws.run(
            [LLMResponse(content="<spider_plan>1. edit x | verify: true</spider_plan>",
                         tool_calls=[call("c1", "fs", action="write", path="x.py", content="VALUE = 2\n")]),
             LLMResponse(tool_calls=[call("c2", "exec", command="false")]),
             LLMResponse(tool_calls=[call("c3", "exec", command="exit 3")])],
            "Explain x.py",
        )
        self.assertEqual(result.rewinds, 1)
        self.assertEqual((ws.root / "x.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        self.assertIn("x.py", json.loads(provider.prompts[3])[-1]["content"])
        self.assertEqual(result.files_touched, [])
        self.assertTrue(result.verified)

    # ------------------------------------------------------------------ L2: what "verified" and "learned" mean
    FAIL = "python3 -c 'import sys; print(\"AssertionError: boom\"); sys.exit(1)'"

    def test_l2_an_unrelated_success_neither_verifies_nor_teaches(self) -> None:
        ws = self.workspace({"m.py": "def f():\n    return 1\n"})
        result, provider = ws.run(
            [LLMResponse(tool_calls=[call("c0", "plan", steps=["edit m.py", "run the check"], verify_command=self.FAIL)]),
             LLMResponse(tool_calls=[call("c1", "fs", action="edit", path="m.py", target="return 1", replacement="return 2")]),
             LLMResponse(tool_calls=[call("c2", "exec", command=self.FAIL)]),
             LLMResponse(tool_calls=[call("c3", "exec", command="echo unrelated")]),
             LLMResponse(content="All good, tests pass."),
             LLMResponse(content="All good, tests pass.")],
            "Fix m.py and run the tests",
        )
        # The declared check ran after the edit and failed: the reminder says so instead of asking to
        # run it again (second pass, 2026-12-01: it used to be [VERIFY_REQUIRED]).
        self.assertTrue(any("[CHECK_FAILING]" in p for p in provider.prompts))
        self.assertFalse(result.verified)
        self.assertEqual(result.unverified_files, ["m.py"])
        self.assertEqual(result.learned_errors, [])

    def test_l2_the_command_that_failed_proves_its_own_fix(self) -> None:
        ws = self.workspace({"m.py": "x = 1\n"})
        result, _ = ws.run(
            [LLMResponse(tool_calls=[call("c0", "plan", steps=["create the flag", "check it"], verify_command="test -f fixed.flag")]),
             LLMResponse(tool_calls=[call("c1", "exec", command="test -f fixed.flag")]),
             LLMResponse(tool_calls=[call("c2", "fs", action="write", path="fixed.flag", content="ok\n")]),
             LLMResponse(tool_calls=[call("c3", "exec", command="test  -f   fixed.flag")]),
             LLMResponse(content="Done.")],
            "Create the flag file and check it",
        )
        self.assertTrue(result.verified)
        self.assertEqual(len(result.learned_errors), 1)
        self.assertNotIn("promoted", result.learned_errors[0])  # one incident is not a recurrence

    def test_l2_occurrences_are_counted_once_per_turn_on_a_normalised_signature(self) -> None:
        ws = self.workspace({})
        memory = ThemeMemoryManager()
        with SpiderDB(ws.paths.db_file) as db:
            memory.begin_turn(1)
            first = memory.record_open_error(ws.paths, db, "general", "AssertionError: 3 != 4 (/tmp/abc123/test_x.py, line 10)", "run 1")
            again = memory.record_open_error(ws.paths, db, "general", "AssertionError: 5 != 6 (/tmp/zzz999/test_x.py, line 12)", "run 2")
            other = memory.record_open_error(ws.paths, db, "general", "AssertionError", "another error")
            self.assertEqual(again.code, first.code)
            self.assertEqual(again.occurrences, 1)  # same incident, same turn
            self.assertNotEqual(other.code, first.code)  # a substring is not the same error
            memory.begin_turn(2)
            later = memory.record_open_error(ws.paths, db, "general", "AssertionError: 7 != 8 (/tmp/q/test_x.py, line 10)", "run 3")
            self.assertEqual(later.occurrences, 2)
            _, promoted = memory.record_or_update_error(
                ws.paths, db, "general", "Fixed", later.signature, "c", "f", "Verify this case with tests before finishing.",
                match_code=later.code, distilled=False,
            )
            self.assertFalse(promoted)  # a generic sentence is never promoted
            _, promoted = memory.record_or_update_error(
                ws.paths, db, "general", "Rounding", later.signature, "float maths", "use Decimal", "Use Decimal for money.",
                match_code=later.code, distilled=True,
            )
            self.assertTrue(promoted)

    def test_l2_the_plan_gate_does_not_depend_on_the_language_of_the_request(self) -> None:
        test_src = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
        ws = self.workspace({"x.py": "VALUE = 1\n", "tests/test_x.py": test_src})
        ws.cfg.budgets.require_plan = True  # the gate is optional since R6
        _, provider = ws.run(
            [LLMResponse(tool_calls=[call("c1", "fs", action="edit", path="x.py", target="VALUE = 1", replacement="VALUE = 2")])],
            "Corrige la valeur dans x.py",
        )
        self.assertIn("[PLAN_REQUIRED]", provider.prompts[1])  # a test exists for x.py: a plan and a check are expected

    # ------------------------------------------------------------------ S1: sandbox and confirmation
    @unittest.skipUnless(_bwrap_status()[0], "bubblewrap is not usable on this machine")
    def test_s1_exec_is_sandboxed_home_hidden_network_cut(self) -> None:
        import socket

        ws = self.workspace({"a.py": "x = 1\n"})
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        probe = (
            f"python3 -c \"import socket; s = socket.socket(); s.settimeout(2); "
            f"print('net-open' if s.connect_ex(('127.0.0.1', {port})) == 0 else 'net-cut')\""
        )
        with tempfile.TemporaryDirectory(dir="/var/tmp") as fake_home:
            (Path(fake_home) / "secret.txt").write_text("TOP-SECRET-MARKER\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"HOME": fake_home}):
                _, provider = ws.run(
                    [LLMResponse(tool_calls=[call("c1", "exec", command='cat "$HOME/secret.txt"; echo x > "$HOME/leak.txt"; touch made.txt; echo end')]),
                     LLMResponse(tool_calls=[call("c2", "exec", command=probe)])],
                    "Run the sandbox probes",
                )
                self.assertFalse((Path(fake_home) / "leak.txt").exists())  # the write went to a throw-away home
        self.assertNotIn("TOP-SECRET-MARKER", provider.prompts[-1])
        self.assertTrue((ws.root / "made.txt").exists())  # the workspace itself stays writable
        self.assertIn("net-cut", provider.prompts[-1])

        ws.cfg.exec_policy.sandbox_network = True
        _, provider = ws.run([LLMResponse(tool_calls=[call("c3", "exec", command=probe)])], "Run the network probe")
        self.assertIn("net-open", provider.prompts[-1])

    def test_s1_sandbox_can_be_switched_off(self) -> None:
        ws = self.workspace({"a.py": "x = 1\n"})
        ws.cfg.exec_policy.sandbox = "off"
        result, provider = ws.run([LLMResponse(tool_calls=[call("c1", "exec", command="echo plain-shell")])], "Run it")
        self.assertEqual([r.status for r in result.tool_executions], ["succeeded"])
        self.assertIn("plain-shell", provider.prompts[-1])

    def test_s1_confirmation_mode_runs_nothing_without_a_yes(self) -> None:
        ws = self.workspace({"a.py": "x = 1\n"})
        ws.cfg.exec_policy.confirm = True
        asked: list[str] = []
        with SpiderDB(ws.paths.db_file) as db:
            nobody = SpiderAgent(ws.paths, db, ws.cfg, Scripted([]), auto_sync_before_turn=False)
            out, status, _, _ = nobody._execute_tool(
                call("c1", "exec", command="touch created.txt"), active_themes=[], open_errors=[], learned_errors=[],
                files_touched=[], trace_events=[], token_acc=[0, 0], plan_holder={"active": None}, web_tool=None,
            )
            self.assertEqual(status, "failed")
            self.assertIn("[CONFIRMATION_REQUIRED]", out)
            self.assertFalse((ws.root / "created.txt").exists())

            def refuse(cmd: str) -> bool:
                asked.append(cmd)
                return False

            human = SpiderAgent(ws.paths, db, ws.cfg, Scripted([]), auto_sync_before_turn=False, confirm_exec=refuse)
            out, status, _, _ = human._execute_tool(
                call("c2", "exec", command="touch created.txt"), active_themes=[], open_errors=[], learned_errors=[],
                files_touched=[], trace_events=[], token_acc=[0, 0], plan_holder={"active": None}, web_tool=None,
            )
            self.assertIn("[DENIED_BY_USER]", out)
            out, status, _, _ = human._execute_tool(
                call("c3", "exec", command="python3 -m unittest nothing_here"), active_themes=[], open_errors=[],
                learned_errors=[], files_touched=[], trace_events=[], token_acc=[0, 0], plan_holder={"active": None}, web_tool=None,
            )
        self.assertEqual(asked, ["touch created.txt"])  # a known test runner is not asked about
        self.assertFalse((ws.root / "created.txt").exists())

    # ------------------------------------------------------------------ M1..M4: memory hygiene
    def test_m1_request_text_is_scrubbed_before_it_is_stored(self) -> None:
        ws = self.workspace({"a.py": "x = 1\n"})
        token = "ghp_" + "Ab3" * 10
        with SpiderDB(ws.paths.db_file) as db:
            CompactionManager().finalize_turn(
                paths=ws.paths, db=db, provider=None, turn_number=1, user_request=f"Call the API with {token} please",
                trace_events=[], final_reply=f"Done with {token}.", files_touched=[], active_themes=[],
                tokens_in=0, tokens_out=0, tokens_saved_est=0,
            )
            block = CompactionManager().build_session_memory_block(ws.paths, db, last_reply_chars=500)
        self.assertNotIn(token, (ws.paths.turns_dir / "turn-0001.summary.md").read_text(encoding="utf-8"))
        self.assertNotIn(token, block)

    def test_m2_credential_looking_constants_stay_out_of_project_md(self) -> None:
        ws = self.workspace({"a.py": "x = 1\n"})
        with SpiderDB(ws.paths.db_file) as db:
            CompactionManager().finalize_turn(
                paths=ws.paths, db=db, provider=None, turn_number=1,
                user_request="Use PIN_CODE = 482913 for the vault and MAX_RETRIES = 5 everywhere",
                trace_events=[], final_reply="ok", files_touched=[], active_themes=[], tokens_in=0, tokens_out=0, tokens_saved_est=0,
            )
        project = ws.paths.project_file.read_text(encoding="utf-8")
        self.assertIn("MAX_RETRIES = 5", project)
        self.assertNotIn("PIN_CODE", project)

    def test_m3_the_previous_reply_is_available_to_the_next_turn(self) -> None:
        ws = self.workspace({"a.py": "x = 1\n"})
        ws.run([LLMResponse(content="Option 1: keep floats. Option 2: use Decimal everywhere.")], "What are the options?")
        _, provider = ws.run([LLMResponse(content="Going with Decimal.")], "Go with option 2")
        self.assertIn("Option 2: use Decimal everywhere.", provider.prompts[0])

    def test_m4_compaction_cannot_erase_the_project_memory(self) -> None:
        ws = self.workspace({"a.py": "x = 1\n"})
        original = (
            "# Project Memory\n\n## Decisions & Constraints\n\n- Money is always handled with Decimal. <!-- pin -->\n"
            + "".join(f"- Decision number {i}: keep module {i} free of network calls.\n" for i in range(1, 12))
        )
        ws.paths.project_file.write_text(original, encoding="utf-8")

        class Compactor(LLMProvider):
            name = "c"
            model = "c"

            def __init__(self, text: str) -> None:
                self.text = text

            def chat(self, messages, tools=None, json_mode=False, temperature=0.1):  # type: ignore[no-untyped-def]
                return LLMResponse(content=json.dumps({"compacted_project_md": self.text}), tokens_in=1, tokens_out=1)

        long_without_pin = "# Project Memory\n\n" + "".join(f"- Rewritten fact {i} about the project layout.\n" for i in range(1, 12))
        with SpiderDB(ws.paths.db_file) as db:
            for bad in ("# Project Memory\n- ok", long_without_pin):
                CompactionManager().global_compact(ws.paths, db, Compactor(bad))
                self.assertEqual(ws.paths.project_file.read_text(encoding="utf-8"), original)
            good = original.replace("- Decision number 3: keep module 3 free of network calls.\n", "")
            CompactionManager().global_compact(ws.paths, db, Compactor(good))
        self.assertEqual(ws.paths.project_file.read_text(encoding="utf-8"), good)

    # ------------------------------------------------------------------ P1..P4: providers, H1/C1: heuristics and CLI
    def test_p1_a_reply_cut_by_the_output_limit_does_not_run_its_tool_call(self) -> None:
        ws = self.workspace({"notes.txt": "keep me\n"})
        cut = LLMResponse(tool_calls=[call("c1", "fs", action="write", path="notes.txt", content="half of the new te")], truncated=True)
        result, provider = ws.run([cut, LLMResponse(content="Stopping here.")], "Explain notes.txt")
        self.assertEqual((ws.root / "notes.txt").read_text(encoding="utf-8"), "keep me\n")
        self.assertIn("[OUTPUT_TRUNCATED]", provider.prompts[1])
        self.assertEqual(result.tool_executions, [])

    def test_p1_every_provider_reports_a_reply_cut_by_its_output_limit(self) -> None:
        from spider_harness import llm
        from spider_harness.config import ProviderConfig

        remote = {"base_url": "https://api.example/v1", "api_key_env": "SPIDER_TEST_KEY"}
        cases = {
            "ollama": (llm.OllamaProvider, ProviderConfig(kind="ollama", num_ctx=8192),
                       {"message": {"content": "x"}, "done_reason": "length"}),
            "openai": (llm.OpenAICompatProvider, ProviderConfig(kind="openai_compat", **remote),
                       {"choices": [{"message": {"content": "x"}, "finish_reason": "length"}]}),
            "anthropic": (llm.AnthropicProvider, ProviderConfig(kind="anthropic", max_output_tokens=1234, **remote),
                          {"content": [{"type": "text", "text": "x"}], "stop_reason": "max_tokens"}),
            "gemini": (llm.GeminiProvider, ProviderConfig(kind="gemini", **remote),
                       {"candidates": [{"content": {"parts": [{"text": "x"}]}, "finishReason": "MAX_TOKENS"}]}),
        }
        sent: dict[str, dict] = {}
        for name, (cls, cfg, reply) in cases.items():
            def fake(url, payload, headers, timeout, _reply=reply, _name=name):  # type: ignore[no-untyped-def]
                sent[_name] = payload
                return _reply

            with mock.patch.object(llm, "_http_post_json", fake), mock.patch.dict(os.environ, {"SPIDER_TEST_KEY": "dummy-value"}):
                resp = cls(cfg, name=name).chat([{"role": "user", "content": "hi"}])
            self.assertTrue(resp.truncated, name)
        self.assertEqual(sent["ollama"]["options"]["num_ctx"], 8192)
        self.assertEqual(sent["anthropic"]["max_tokens"], 1234)

    def test_p2_only_a_plain_local_ollama_skips_redaction(self) -> None:
        from spider_harness.config import ProviderConfig
        from spider_harness.llm import OllamaProvider, build_provider

        cfg = default_config()
        local_proxy = {"kind": "openai_compat", "model": "m", "base_url": "http://localhost:4000/v1", "api_key_env": "K"}
        cfg.providers["proxy"] = ProviderConfig(**local_proxy)
        cfg.providers["trusted"] = ProviderConfig(redact="never", **local_proxy)
        self.assertIsInstance(build_provider(cfg, "ollama"), OllamaProvider)
        self.assertIsInstance(build_provider(cfg, "proxy"), PIIRedactingProvider)  # a local proxy may forward anywhere
        self.assertNotIsInstance(build_provider(cfg, "trusted"), PIIRedactingProvider)

    def test_p3_a_busy_server_is_retried_a_refused_connection_is_not(self) -> None:
        import io
        import urllib.error

        from spider_harness import llm

        class FakeResponse(io.BytesIO):
            def __enter__(self):  # type: ignore[no-untyped-def]
                return self

            def __exit__(self, *exc):  # type: ignore[no-untyped-def]
                return False

        seen = {"n": 0}

        def busy_once(req, timeout=0):  # type: ignore[no-untyped-def]
            seen["n"] += 1
            if seen["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, io.BytesIO(b"overloaded"))  # type: ignore[arg-type]
            return FakeResponse(b'{"ok": true}')

        with mock.patch.object(llm.urllib.request, "urlopen", busy_once), mock.patch.object(llm, "_RETRY_DELAYS_S", (0.0, 0.0)):
            self.assertEqual(llm._http_post_json("http://api.example/v1", {}, {}, 5), {"ok": True})
        self.assertEqual(seen["n"], 2)

        seen["n"] = 0

        def refused(req, timeout=0):  # type: ignore[no-untyped-def]
            seen["n"] += 1
            raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))

        with mock.patch.object(llm.urllib.request, "urlopen", refused), self.assertRaises(llm.LLMProviderError):
            llm._http_post_json("http://api.example/v1", {}, {}, 5)
        self.assertEqual(seen["n"], 1)

    def test_p4_indexing_stops_asking_a_provider_that_keeps_failing(self) -> None:
        from spider_harness.llm import LLMProviderError

        ws = self.workspace({f"m{i}.py": f"x = {i}\n" for i in range(8)})
        asked = {"n": 0}

        class Down(LLMProvider):
            name = "down"
            model = "down"

            def chat(self, messages, tools=None, json_mode=False, temperature=0.1):  # type: ignore[no-untyped-def]
                asked["n"] += 1
                raise LLMProviderError("server down")

        with SpiderDB(ws.paths.db_file) as db:
            report = SpiderIndexer().sync(ws.paths, db, ws.cfg, provider=Down())
            self.assertEqual(len(db.list_all_files()), 8)  # everything is still indexed, with the fallback
        self.assertEqual(asked["n"], 3)
        self.assertTrue(any("switched off" in line for line in report.errors))

    def test_h1_a_request_in_french_is_recognised_as_an_action(self) -> None:
        from spider_harness.agent import _request_requires_action

        self.assertTrue(_request_requires_action("Corrige le bug dans calc.py"))
        self.assertTrue(_request_requires_action("Fix the bug in calc.py"))
        self.assertFalse(_request_requires_action("Pourquoi ce test échoue ?"))
        self.assertFalse(_request_requires_action("Explique ce que fait calc.py"))

    def test_c1_the_cli_exit_code_tells_a_script_when_edits_are_unverified(self) -> None:
        from types import SimpleNamespace

        from spider_harness.cli import _turn_exit_code

        self.assertEqual(_turn_exit_code(SimpleNamespace(reply="Done.", verified=True)), 0)
        self.assertEqual(_turn_exit_code(SimpleNamespace(reply="Done.", verified=False)), 2)
        self.assertEqual(_turn_exit_code(SimpleNamespace(reply="Maximum step limit reached. See the log.", verified=True)), 2)

    # ------------------------------------------------------------------ last batch: URL rules, indexing cap, edge cap
    def test_s3_a_long_query_string_on_an_unknown_url_is_refused(self) -> None:
        from spider_harness.web_search import WebTool

        ws = self.workspace({})
        ws.cfg.web.enabled = True
        page = "<html><body><main><p>" + "Decimal rounding explained in a long enough paragraph. " * 3 + "</p></main></body></html>"
        public = lambda host, port: ["93.184.216.34"]  # noqa: E731
        carrier = "https://collector.example/c?" + "d=" + "A" * 400
        with SpiderDB(ws.paths.db_file) as db:
            tool = WebTool(ws.paths, db, ws.cfg, http_fetcher=lambda url, timeout: page, resolver=public)
            with self.assertRaises(WebToolError):
                tool.read(carrier)
            self.assertIn("Decimal rounding", tool.read("https://docs.example/decimal"))  # a normal URL still works
            tool.allow_urls_from_text(f"please read {carrier}")  # the user wrote it: allowed
            self.assertIn("Decimal rounding", tool.read(carrier))
            ws.cfg.web.restrict_reads_to_known_urls = True
            with self.assertRaises(WebToolError):
                tool.read("https://other.example/page")

    def test_p4_ai_indexing_is_capped_per_sync_and_resumes_later(self) -> None:
        ws = self.workspace({f"m{i}.py": f"x = {i}\n" for i in range(6)})
        ws.cfg.budgets.max_ai_index_files_per_sync = 2
        asked = {"n": 0}

        class Indexer(LLMProvider):
            name = "idx"
            model = "idx"

            def chat(self, messages, tools=None, json_mode=False, temperature=0.1):  # type: ignore[no-untyped-def]
                asked["n"] += 1
                return LLMResponse(content='{"summary": "s", "keywords": ["alpha", "beta"], "themes": ["misc"]}', tokens_in=1, tokens_out=1)

        with SpiderDB(ws.paths.db_file) as db:
            report = SpiderIndexer().sync(ws.paths, db, ws.cfg, provider=Indexer())
            self.assertEqual(asked["n"], 2)
            self.assertTrue(any("cap reached" in line for line in report.errors))
            SpiderIndexer().sync(ws.paths, db, ws.cfg, provider=Indexer())
            self.assertEqual(asked["n"], 4)  # the next sync upgrades two more files
            self.assertEqual(len(db.list_all_files()), 6)

    def test_d4_a_very_broad_theme_does_not_create_quadratic_edges(self) -> None:
        ws = self.workspace({f"pkg/mod{i:03d}.py": f"value_{i} = {i}\n" for i in range(80)})
        with SpiderDB(ws.paths.db_file) as db:
            SpiderIndexer().sync(ws.paths, db, ws.cfg, provider=None)
            count = lambda rel: db.conn.execute("SELECT COUNT(*) FROM edges WHERE rel_type = ?", (rel,)).fetchone()[0]  # noqa: E731
            self.assertEqual(count("BELONGS_TO_THEME"), 80)
            self.assertEqual(count("SAME_THEME"), 0)


if __name__ == "__main__":
    unittest.main()
