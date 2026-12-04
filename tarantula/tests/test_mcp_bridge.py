"""End-to-end tests for the single-command MCP bridge against mock_mcp_server.py."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from spider_harness.config import MCPServerConfig, SpiderPaths, default_config, ensure_spider_dirs
from spider_harness.db import SpiderDB
from spider_harness.graph import ContextPacker
from spider_harness.mcp_bridge import MCPBridge
from spider_harness.tokens import estimate_tokens, read_run_slice


class TestMCPBridge(unittest.TestCase):
    def test_stdio_mcp_progressive_disclosure_and_truncation(self) -> None:
        mock_server = Path(__file__).resolve().parent / "mock_mcp_server.py"
        with tempfile.TemporaryDirectory() as tmp:
            paths = SpiderPaths.from_root(tmp)
            ensure_spider_dirs(paths)
            cfg = default_config()
            cfg.budgets.tool_output_tokens = 200
            cfg.mcp_servers["mock"] = MCPServerConfig(
                name="mock",
                transport="stdio",
                command=[sys.executable, "-u", str(mock_server)],
                timeout_seconds=10,
            )

            with SpiderDB(paths.db_file) as db:
                bridge = MCPBridge(paths, db, cfg)
                try:
                    ref = bridge.refresh("mock")
                    self.assertIn("3 tool(s)", ref)
                    lst = bridge.execute("list")
                    self.assertIn("`mock` (3 tool(s) cached)", lst)

                    found = bridge.execute("find", query="adds numbers")
                    self.assertIn("mock.add_numbers(a: num*, b: num*)", found)

                    schema = bridge.execute("schema", target="mock.add_numbers")
                    self.assertIn('"a"', schema)
                    self.assertIn('"b"', schema)

                    res_add = bridge.execute(
                        "call", target="mock.add_numbers", arguments={"a": 19, "b": 23}
                    )
                    self.assertIn("sum=42", res_add)
                    self.assertIn("EXTERNAL MCP DATA", res_add)

                    # Single-pass find + exec when query resolves unambiguously and arguments are provided
                    one_pass_find = bridge.execute(
                        "find", query="adds numbers", arguments={"a": 7, "b": 8}
                    )
                    self.assertIn("sum=15", one_pass_find)

                    # Required-arg check without crashing on missing args
                    missing_args = bridge.execute(
                        "find", query="adds numbers", arguments={"a": 7}
                    )
                    self.assertIn("[MCP_MISSING_ARGS]", missing_args)
                    self.assertIn("b", missing_args)

                    # Single-pass bare tool name auto-resolve on call
                    bare_call = bridge.execute(
                        "call", target="add_numbers", arguments={"a": 4, "b": 6}
                    )
                    self.assertIn("sum=10", bare_call)

                    # ContextPack surfaces compact 1-line matched signature directly
                    pack = ContextPacker().build_context_pack(
                        db, query="use add_numbers to sum integers", budget_tokens=600
                    )
                    self.assertIn("Matched: `mock.add_numbers(a: num*, b: num*)`", pack.text)

                    res_big = bridge.execute(
                        "call", target="mock.big_dump", arguments={"lines": 350}
                    )
                    self.assertLessEqual(estimate_tokens(res_big), 300)
                    self.assertIn("spider read-run", res_big)

                    run_files = list(paths.runs_dir.glob("*.txt"))
                    self.assertEqual(len(run_files), 1)
                    slice_txt = read_run_slice(paths.runs_dir, run_files[0].name, 10, 15)
                    self.assertIn("10: line-0010", slice_txt)
                    self.assertIn("15: line-0015", slice_txt)

                    saved = bridge.estimate_schema_tokens_saved()
                    self.assertGreater(saved, 50)
                finally:
                    bridge.close()


if __name__ == "__main__":
    unittest.main()
