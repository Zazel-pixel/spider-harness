"""Tests for DOM-filtered BM25 web tool, <spider_next> cut-and-reinject, and [BLOCKED_PIVOT]."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from spider_harness.agent import SpiderAgent
from spider_harness.config import SpiderPaths, default_config, ensure_spider_dirs
from spider_harness.db import SpiderDB
from spider_harness.llm import LLMResponse, LLMToolCall, MockLLMProvider
from spider_harness.memory import CompactionManager, extract_inline_plan, extract_next_step
from spider_harness.tokens import estimate_tokens
from spider_harness.web_search import (
    WebTool,
    WebToolError,
    extract_semantic_blocks,
    parse_ddg_lite_results,
    rank_blocks_bm25,
)

SAMPLE_DOC_HTML = """
<html>
<head><title>Python Decimal Docs</title><script>console.log('tracking noise');</script></head>
<body>
  <header><nav><a href="/">Home</a><p>Cookie consent banner short</p></nav></header>
  <aside><p>Sponsored sidebar promotion about unrelated cloud hosting products and deals.</p></aside>
  <main>
    <h1>Decimal Fixed Point Arithmetic</h1>
    <p>Python provides the decimal module in the standard library for exact decimal floating point arithmetic.</p>
    <h2>Currency Rounding with ROUND_HALF_UP</h2>
    <p>Use quantize with ROUND_HALF_UP when computing financial totals or tax rates to avoid binary float drift.</p>
    <pre><code>from decimal import Decimal, ROUND_HALF_UP
total = (Decimal("10.05") * Decimal("0.15")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)</code></pre>
    <h2>Unrelated Historical Notes</h2>
    <p>In older systems, binary floating point representations were sometimes displayed directly without rounding.</p>
    <ul>
      <li>OK</li>
      <li>Always construct Decimal from string literals rather than Python floats to preserve exactness.</li>
    </ul>
  </main>
  <footer><p>Copyright 2026 Documentation Foundation. All rights reserved everywhere.</p></footer>
</body>
</html>
"""

SAMPLE_DDG_HTML = """
<html><body><table>
<tr><td><a class="result-link" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.python.org%2F3%2Flibrary%2Fdecimal.html">decimal — Decimal fixed point arithmetic</a></td></tr>
<tr><td class="result-snippet">Standard library module for exact decimal rounding with ROUND_HALF_UP.</td></tr>
<tr><td><a class="result-link" href="https://example.org/rounding">Currency Rounding Guide</a></td></tr>
<tr><td class="result-snippet">Practical examples for Decimal quantize in Python.</td></tr>
</table></body></html>
"""


def _offline_resolver(host: str, port: int) -> list[str]:
    """Tests never touch the network: literal IPs resolve to themselves, any name to a public address."""
    import ipaddress

    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        return ["93.184.216.34"]


_RESOLVER_PATCH = __import__("unittest.mock").mock.patch("spider_harness.web_search._system_resolver", _offline_resolver)


def setUpModule() -> None:
    _RESOLVER_PATCH.start()


def tearDownModule() -> None:
    _RESOLVER_PATCH.stop()


class TestWebAndPivot(unittest.TestCase):
    def test_extract_semantic_blocks_and_bm25_ranking(self) -> None:
        blocks = extract_semantic_blocks(SAMPLE_DOC_HTML)
        combined = "\n".join(b.text for b in blocks)
        # Nav, script, aside, footer, and short <li> stubs must be stripped
        self.assertNotIn("tracking noise", combined)
        self.assertNotIn("Cookie consent", combined)
        self.assertNotIn("Sponsored sidebar", combined)
        self.assertNotIn("Copyright 2026", combined)
        self.assertNotIn("\nOK\n", combined)

        # Meaningful paragraphs, code block, and long list item inside <main> must be kept
        self.assertIn("quantize with ROUND_HALF_UP", combined)
        self.assertIn("from decimal import Decimal", combined)
        self.assertIn("Always construct Decimal from string literals", combined)

        ranked, total = rank_blocks_bm25(blocks, query="ROUND_HALF_UP Decimal quantize", max_tokens=160)
        self.assertEqual(total, len(blocks))
        ranked_text = "\n".join(b.text for b in ranked)
        self.assertLessEqual(estimate_tokens(ranked_text), 180)
        self.assertIn("ROUND_HALF_UP", ranked_text)
        # Preserved in natural page order
        self.assertEqual([b.index for b in ranked], sorted(b.index for b in ranked))

    def test_parse_ddg_lite_results(self) -> None:
        res = parse_ddg_lite_results(SAMPLE_DDG_HTML, limit=5)
        self.assertEqual(len(res), 2)
        self.assertEqual(res[0]["url"], "https://docs.python.org/3/library/decimal.html")
        self.assertIn("ROUND_HALF_UP", res[0]["snippet"])

    def test_web_tool_search_read_cache_pii_ssrf_and_quotas(self) -> None:
        fetch_calls: list[str] = []

        def fake_fetch(url: str, _timeout: int) -> str:
            fetch_calls.append(url)
            if "duckduckgo.com" in url:
                return SAMPLE_DDG_HTML
            return SAMPLE_DOC_HTML

        with tempfile.TemporaryDirectory() as tmp:
            paths = SpiderPaths.from_root(tmp)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.privacy.custom_terms = ["AcmeSecretProj"]
            cfg.web.max_searches_per_turn = 1
            cfg.web.max_reads_per_turn = 2
            cfg.web.max_output_tokens = 180

            with SpiderDB(paths.db_file) as db:
                wt = WebTool(paths, db, cfg, http_fetcher=fake_fetch)

                # SSRF protection blocks loopback and file:// URLs
                with self.assertRaises(WebToolError):
                    wt.read("http://127.0.0.1:8080/admin")
                with self.assertRaises(WebToolError):
                    wt.read("file:///etc/passwd")

                # Search scrubs PII/custom terms before sending query
                s_out = wt.execute("search", query="python decimal AcmeSecretProj alice@corp.io")
                self.assertEqual(len(fetch_calls), 1)
                self.assertNotIn("AcmeSecretProj", fetch_calls[0])
                self.assertNotIn("alice%40corp.io", fetch_calls[0])
                self.assertIn("docs.python.org/3/library/decimal.html", s_out)
                self.assertIn("EXTERNAL WEB SEARCH DATA", s_out)

                # Quota enforced on 2nd search in same turn
                with self.assertRaises(WebToolError):
                    wt.execute("search", query="another query")

                # Read extracts paragraphs+code and caches into SQLite web_cache
                r1 = wt.execute(
                    "read",
                    url="https://docs.python.org/3/library/decimal.html",
                    query="ROUND_HALF_UP",
                )
                self.assertIn("EXTERNAL WEB DATA", r1)
                self.assertIn("ROUND_HALF_UP", r1)
                self.assertEqual(len(fetch_calls), 2)

                # Second read of same URL hits SQLite web_cache (no extra HTTP fetch!)
                r2 = wt.execute(
                    "read",
                    url="https://docs.python.org/3/library/decimal.html",
                    query="string literals",
                )
                self.assertEqual(len(fetch_calls), 2)
                self.assertIn("string literals", r2)

    def test_spider_next_cut_and_reinject_and_blocked_pivot(self) -> None:
        raw = "Checking config.\n<spider_next>Run tests/test_app.py after editing.</spider_next>"
        clean, nxt = extract_next_step(raw)
        self.assertEqual(clean, "Checking config.")
        self.assertEqual(nxt, "Run tests/test_app.py after editing.")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("X = 1\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = False
            cfg.budgets.require_verify_after_edit = False

            seen_messages: list[list[dict]] = []

            def handler(messages, _tools, _json_mode):
                seen_messages.append([dict(m) for m in messages])
                step = len(seen_messages)
                if step == 1:
                    return LLMResponse(
                        content="<spider_next>Read app.py lines 1-5 then check alternatives.</spider_next>",
                        tool_calls=[
                            LLMToolCall(
                                id="s1",
                                name="fs",
                                arguments={"action": "read", "path": "app.py", "start_line": 1, "end_line": 5},
                            )
                        ],
                    )
                if step == 2:
                    # 1st duplicate
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="s2",
                                name="fs",
                                arguments={"action": "read", "path": "app.py", "start_line": 1, "end_line": 5},
                            )
                        ]
                    )
                if step == 3:
                    # 2nd consecutive duplicate -> triggers [BLOCKED_PIVOT]
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="s3",
                                name="fs",
                                arguments={"action": "read", "path": "app.py", "start_line": 1, "end_line": 5},
                            )
                        ]
                    )
                return LLMResponse(
                    content=(
                        "Done inspecting.\n"
                        "<spider_next>Proceed to test suite next turn.</spider_next>\n"
                        "<spider_pair>\n"
                        "?: Inspect app.py\n"
                        "=: done\n"
                        "+: Inspected.\n"
                        "-: Proceed to test suite next turn.\n"
                        "</spider_pair>"
                    )
                )

            provider = MockLLMProvider(handler=handler)
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, cfg, provider, auto_sync_before_turn=False)
                res = agent.run_turn("Inspect app.py")

                # Tag was stripped from assistant history & visible reply
                self.assertNotIn("<spider_next>", res.reply)
                self.assertEqual(res.next_step, "Proceed to test suite next turn.")

                # Step 1 tool output had [NEXT_STEP] reinjected
                step2_tool_msg = seen_messages[1][-1]["content"]
                self.assertIn("[NEXT_STEP] Read app.py lines 1-5 then check alternatives.", step2_tool_msg)

                # Step 3 duplicate triggered [BLOCKED_PIVOT] with web/existing feature guidance
                step4_tool_msg = seen_messages[3][-1]["content"]
                self.assertIn("[BLOCKED_PIVOT]", step4_tool_msg)
                self.assertIn("web", step4_tool_msg)

                # Persisted in kv_state and surfaced in next turn's memory block
                self.assertEqual(db.get_state("next_step"), "Proceed to test suite next turn.")
                mem_block = CompactionManager().build_session_memory_block(paths, db, keep_last=3)
                self.assertIn("## Queued Next Action", mem_block)
                self.assertIn("Proceed to test suite next turn.", mem_block)

    def test_spider_pair_remaining_feeds_next_step_and_clears_when_done(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("X = 1\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = False
            cfg.budgets.require_verify_after_edit = False

            turn_idx = {"n": 0}

            def handler(_messages, _tools, _json_mode):
                turn_idx["n"] += 1
                if turn_idx["n"] == 1:
                    return LLMResponse(
                        content=(
                            "Step 1 complete.\n"
                            "<spider_pair>\n"
                            "?: Refactor app.py\n"
                            "+: Mapped X in app.py.\n"
                            "-: Update X = 2 and run unit tests.\n"
                            "</spider_pair>"
                        )
                    )
                return LLMResponse(
                    content=(
                        "All finished.\n"
                        "<spider_pair>\n"
                        "?: Finish app.py\n"
                        "+: Updated X = 2 and verified.\n"
                        "</spider_pair>"
                    )
                )

            provider = MockLLMProvider(handler=handler)
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, cfg, provider, auto_sync_before_turn=False)
                r1 = agent.run_turn("Refactor app.py")
                self.assertEqual(r1.next_step, "Update X = 2 and run unit tests.")
                self.assertEqual(db.get_state("next_step"), "Update X = 2 and run unit tests.")

                r2 = agent.run_turn("Finish app.py")
                self.assertIsNone(r2.next_step)
                self.assertIsNone(db.get_state("next_step"))

    def test_inline_plan_auto_verify_active_tools_and_empty_reply_fallback(self) -> None:
        raw_plan = "<spider_plan>1. Fix val in cfg.py | 2. Verify | verify: python3 -c \"import cfg\"</spider_plan>"
        clean_p, parsed_p = extract_inline_plan(raw_plan)
        self.assertEqual(clean_p, "")
        self.assertIsNotNone(parsed_p)
        assert parsed_p is not None
        self.assertEqual(parsed_p["steps"], ["Fix val in cfg.py", "Verify"])
        self.assertEqual(parsed_p["verify_command"], 'python3 -c "import cfg"')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "cfg.py").write_text("FLAG = False\n", encoding="utf-8")
            paths = SpiderPaths.from_root(root)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.require_plan = True
            cfg.budgets.require_verify_after_edit = True

            seen_tools: list[list[str]] = []
            seen_messages: list[list[dict]] = []

            def handler(messages, tools, _json_mode):
                seen_tools.append([t["function"]["name"] for t in (tools or [])])
                seen_messages.append(messages)
                step = len(seen_messages)
                if step == 1:
                    # Inline <spider_plan> bypasses Plan Gate on step 1; intentional target mismatch returns lines
                    return LLMResponse(
                        content="<spider_plan>1. Set FLAG=True | verify: python3 -c \"import cfg\"</spider_plan>",
                        tool_calls=[
                            LLMToolCall(
                                id="f1",
                                name="fs",
                                arguments={
                                    "action": "edit",
                                    "path": "cfg.py",
                                    "target": "FLAG = WRONG",
                                    "replacement": "FLAG = True",
                                },
                            )
                        ],
                    )
                if step == 2:
                    # Short file lines returned inline in failed edit error -> immediate fix + auto-verify in 1 call
                    self.assertIn("1: FLAG = False", messages[-1]["content"])
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="f2",
                                name="fs",
                                arguments={
                                    "action": "edit",
                                    "path": "cfg.py",
                                    "target": "FLAG = False",
                                    "replacement": "FLAG = True",
                                    "verify_command": f'{sys.executable} -c "import cfg; assert cfg.FLAG is True"',
                                },
                            )
                        ]
                    )
                if step == 3:
                    # Simulate empty response -> triggers [CONTINUE] nudge
                    return LLMResponse(content="")
                # Final reply puts answer only inside <spider_pair> -> falls back to +: done_summary
                return LLMResponse(
                    content=(
                        "<spider_pair>\n"
                        "?: Set FLAG=True in cfg.py\n"
                        "+: Updated cfg.py FLAG=True and verified.\n"
                        "</spider_pair>"
                    )
                )

            provider = MockLLMProvider(handler=handler)
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, cfg, provider, auto_sync_before_turn=False)
                res = agent.run_turn("Update `cfg.py` so FLAG is True")

                # No MCP servers configured -> `mcp` omitted from active tools
                self.assertEqual(seen_tools[0], ["plan", "ctx", "fs", "exec", "web"])
                self.assertIsNotNone(res.plan)
                assert res.plan is not None
                self.assertEqual(res.plan["steps"], ["Set FLAG=True"])
                self.assertEqual(res.reply, "Updated cfg.py FLAG=True and verified.")
                self.assertIn("FLAG = True", (root / "cfg.py").read_text("utf-8"))

                # Mid-loop compaction summarizes older tool messages and large assistant tool_call payloads
                msgs = [
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "name": "fs", "arguments": {"action": "write", "content": "X" * 300}}]},
                    {"role": "tool", "content": "00000000-0000-4000-8000-000000000001 fs\n" + ("line\n" * 60)},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "2", "name": "exec", "arguments": {"command": "ok"}}]},
                    {"role": "tool", "content": "short2"},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": "3", "name": "exec", "arguments": {"command": "ok2"}}]},
                    {"role": "tool", "content": "short3"},
                ]
                agent.config.budgets.history_compact_trigger_tokens = 0  # test the trimming itself, not its trigger
                agent._compact_mid_loop_messages(msgs)
                self.assertEqual(msgs[0]["tool_calls"][0]["arguments"]["content"], "<compacted 300 chars>")
                # Tool results now stay readable while they fit `history_tool_tokens` (they used to be
                # summarised as soon as two newer results existed)...
                self.assertNotIn("[tool summary]", msgs[1]["content"])
                # ...and are summarised, oldest first, once the budget is exceeded.
                cfg.budgets.history_tool_tokens = 0
                agent._compact_mid_loop_messages(msgs)
                self.assertIn("[tool summary]", msgs[1]["content"])


if __name__ == "__main__":
    unittest.main()
