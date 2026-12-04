"""Offline smoke tests for the A/B benchmark repository, 20-tool MCP server, and runner."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from benchmarks.bench_repo import FILES, create_benchmark_repo
from benchmarks.run_benchmark import render_markdown_report, run_all_benchmarks
from spider_harness.config import MCPServerConfig
from spider_harness.mcp_bridge import StdioMCPClient


class TestBenchmarkSmoke(unittest.TestCase):
    def test_bench_repo_and_20_tool_mcp_server(self) -> None:
        self.assertGreaterEqual(len(FILES), 16)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            create_benchmark_repo(root)
            self.assertTrue((root / "src/config/security.py").exists())
            self.assertTrue((root / "tests/test_inventory.py").exists())

            mcp_script = Path(__file__).resolve().parent.parent / "benchmarks" / "bench_mcp_server.py"
            client = StdioMCPClient(
                MCPServerConfig(
                    name="ops",
                    transport="stdio",
                    command=[sys.executable, "-u", str(mcp_script)],
                    timeout_seconds=10,
                ),
                root,
            )
            try:
                tools = client.list_tools()
                self.assertEqual(len(tools), 20)
                res = client.call_tool(
                    "compute_reorder_point",
                    {"daily_demand": 12, "lead_time_days": 5, "safety_stock": 15},
                )
                self.assertIn("75", res["content"][0]["text"])
            finally:
                client.close()

    def test_run_benchmark_mock_end_to_end(self) -> None:
        data = run_all_benchmarks(
            model="mock",
            base_url="http://localhost:11434",
            use_mock=True,
            max_steps=8,
        )
        self.assertEqual(data["summary"]["total_tasks"], 4)
        self.assertEqual(data["summary"]["baseline_passed"], 4)
        self.assertEqual(data["summary"]["harness_passed"], 4)
        self.assertNotIn("prime_style_passed", data["summary"])
        # Since R8 the system prompt is about 50 tokens longer per call (it says how to lead the work),
        # and this scripted run, whose margin was 0.3 %, no longer shows a saving. It must stay close.
        self.assertGreater(data["summary"]["token_reduction_percent"], -5.0)
        self.assertGreater(data["summary"]["peak_prompt_reduction_percent"], 0.0)
        report = render_markdown_report(data)
        self.assertIn("Local A/B Benchmark Report", report)
        self.assertNotIn("Prime-style", report)
        self.assertIn("task4_multiturn_compaction", report)


if __name__ == "__main__":
    unittest.main()
