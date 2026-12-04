#!/usr/bin/env python3
"""Reproducible local A/B benchmark: Baseline (without harness) vs. spider-harness."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.bench_repo import create_benchmark_repo
from spider_harness.agent import SpiderAgent
from spider_harness.config import (
    MCPServerConfig,
    ProviderConfig,
    SpiderConfig,
    SpiderPaths,
    default_config,
    ensure_spider_dirs,
    write_default_config,
)
from spider_harness.db import SpiderDB
from spider_harness.indexer import SpiderIndexer
from spider_harness.llm import LLMProvider, LLMResponse, LLMToolCall, MockLLMProvider, OllamaProvider
from spider_harness.mcp_bridge import MCPBridge, StdioMCPClient
from spider_harness.tokens import estimate_tokens

BENCH_MCP_SERVER = Path(__file__).resolve().parent / "bench_mcp_server.py"


@dataclass(slots=True)
class ModeMetrics:
    task_id: str
    mode: str  # "baseline" or "harness"
    passed: bool
    tokens_in: int = 0
    tokens_out: int = 0
    total_tokens: int = 0
    peak_prompt_tokens: int = 0
    llm_calls: int = 0
    wall_time_s: float = 0.0
    duplicates_blocked: int = 0
    learned_errors: list[str] = field(default_factory=list)
    setup_sync_tokens: int = 0
    notes: str = ""


class CountingProvider(LLMProvider):
    """Transparent wrapper tracking exact per-call prompt peaks and LLM call counts."""

    def __init__(self, inner: LLMProvider) -> None:
        self.inner = inner
        self.name = inner.name
        self.model = inner.model
        self.calls_count = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.peak_prompt_tokens = 0

    def reset_counters(self) -> None:
        self.calls_count = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.peak_prompt_tokens = 0

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
        temperature: float = 0.1,
    ) -> LLMResponse:
        resp = self.inner.chat(messages, tools=tools, json_mode=json_mode, temperature=temperature)
        self.calls_count += 1
        self.tokens_in += resp.tokens_in
        self.tokens_out += resp.tokens_out
        if resp.tokens_in > self.peak_prompt_tokens:
            self.peak_prompt_tokens = resp.tokens_in
        return resp


def _baseline_tools(mcp_tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "fs",
                "description": "Read, edit, write, or search files in the repository.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["read", "edit", "write", "search"]},
                        "path": {"type": "string"},
                        "start_line": {"type": "integer"},
                        "end_line": {"type": "integer"},
                        "target": {"type": "string"},
                        "replacement": {"type": "string"},
                        "content": {"type": "string"},
                        "pattern": {"type": "string"},
                    },
                    "required": ["action"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "exec",
                "description": "Run a shell command in the workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                    "required": ["command"],
                },
            },
        },
    ]
    for mt in mcp_tools:
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": f"mcp__{mt['name']}",
                    "description": str(mt.get("description") or ""),
                    "parameters": mt.get("inputSchema") or {"type": "object", "properties": {}},
                },
            }
        )
    return tools


def _naive_full_repo_dump(root: Path) -> str:
    """Simulate baseline context injection without keyword graph or ContextPacker."""
    chunks: list[str] = ["### Full Repository Files Overview"]
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root).as_posix()
        text = p.read_text(encoding="utf-8", errors="replace").strip()
        chunks.append(f"#### {rel}\n```python\n{text}\n```")
    return "\n\n".join(chunks)


def _exec_baseline_tool(
    root: Path,
    tc: LLMToolCall,
    mcp_client: StdioMCPClient,
) -> str:
    name = tc.name
    args = tc.arguments or {}
    if name == "fs":
        action = str(args.get("action") or "").lower()
        rel = str(args.get("path") or "")
        target = (root / rel).resolve()
        if root.resolve() not in target.parents and target != root.resolve():
            return "Error: path outside workspace."
        if action == "read":
            if not rel or not target.exists() or not target.is_file():
                return f"File not found: {rel}"
            lines = target.read_text(encoding="utf-8").splitlines()
            start = max(1, int(args.get("start_line") or 1))
            end = max(start, int(args.get("end_line") or len(lines)))
            return "\n".join(f"{i}: {ln}" for i, ln in enumerate(lines[start - 1 : end], start=start))
        if action == "edit":
            if not rel or not target.exists() or not target.is_file():
                return f"File not found: {rel}"
            needle = str(args.get("target") or "")
            repl = str(args.get("replacement") or "")
            if not needle:
                return "Error: empty target."
            txt = target.read_text(encoding="utf-8")
            if needle not in txt:
                return f"Target not found in {rel}"
            target.write_text(txt.replace(needle, repl, 1), encoding="utf-8")
            return f"Edited {rel}"
        if action == "write":
            if not rel or (target.exists() and target.is_dir()):
                return f"Error: invalid file path {rel!r}"
            target.parent.mkdir(parents=True, exist_ok=True)
            content = str(args.get("content") or "")
            target.write_text(content, encoding="utf-8")
            return f"Wrote {rel}"
        if action == "search":
            try:
                pat = re.compile(str(args.get("pattern") or ""))
            except re.error as exc:
                return f"Invalid regex: {exc}"
            hits = []
            for fp in sorted(root.rglob("*.py")):
                for idx, ln in enumerate(fp.read_text(encoding="utf-8").splitlines(), start=1):
                    if pat.search(ln):
                        hits.append(f"{fp.relative_to(root)}:{idx}: {ln.strip()}")
            return "\n".join(hits[:30]) or "No matches."
        return f"Unknown fs action: {action}"

    if name == "exec":
        cmd = str(args.get("command") or "")
        try:
            proc = subprocess.run(
                cmd, shell=True, cwd=str(root), capture_output=True, text=True, timeout=30, check=False
            )
            return f"exit_code={proc.returncode}\n{(proc.stdout + proc.stderr).strip()}"
        except subprocess.TimeoutExpired:
            return "Timeout after 30s."

    if name.startswith("mcp__"):
        mcp_tool_name = name[len("mcp__") :]
        res = mcp_client.call_tool(mcp_tool_name, args)
        blocks = res.get("content") or []
        return "\n".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict))

    return f"Unknown tool: {name}"


def _run_baseline_turns(
    root: Path,
    provider: CountingProvider,
    turns: list[str],
    max_steps: int,
) -> tuple[list[str], float]:
    srv_cfg = MCPServerConfig(
        name="ops",
        transport="stdio",
        command=[sys.executable, "-u", str(BENCH_MCP_SERVER)],
        timeout_seconds=10,
    )
    mcp_client = StdioMCPClient(srv_cfg, root)
    t0 = time.perf_counter()
    replies: list[str] = []
    try:
        mcp_tools = mcp_client.list_tools()
        tools = _baseline_tools(mcp_tools)
        repo_dump = _naive_full_repo_dump(root)
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    "You are a software engineering assistant. Use `fs`, `exec`, and MCP tools to complete tasks. "
                    "Always verify code changes by running the relevant `python3 -m unittest` test file."
                ),
            }
        ]
        for idx, user_prompt in enumerate(turns):
            turn_content = f"{repo_dump}\n\n## Request\n{user_prompt}" if idx == 0 else user_prompt
            messages.append({"role": "user", "content": turn_content})
            reply = ""
            for _step in range(max_steps):
                resp = provider.chat(messages, tools=tools, temperature=0.1)
                if not resp.tool_calls:
                    reply = resp.content.strip()
                    messages.append({"role": "assistant", "content": reply})
                    break
                messages.append(
                    {
                        "role": "assistant",
                        "content": resp.content,
                        "tool_calls": [
                            {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                            for tc in resp.tool_calls
                        ],
                    }
                )
                for tc in resp.tool_calls:
                    out = _exec_baseline_tool(root, tc, mcp_client)
                    messages.append(
                        {"role": "tool", "tool_call_id": tc.id, "name": tc.name, "content": out}
                    )
            replies.append(reply)
    finally:
        mcp_client.close()
    return replies, time.perf_counter() - t0


def _parse_pi_json_output(raw_stdout: str) -> tuple[str, int, int, int, int]:
    """Extract reply text and exact token/call usage from `pi --mode json` JSONL output."""
    tokens_in = 0
    tokens_out = 0
    peak_in = 0
    llm_calls = 0
    last_reply = ""
    any_json = False

    for raw_line in (raw_stdout or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        any_json = True
        if ev.get("type") != "message_end":
            continue
        msg = ev.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        llm_calls += 1
        usage = msg.get("usage") or {}
        inp = int(usage.get("input") or 0)
        out = int(usage.get("output") or 0)
        tokens_in += inp
        tokens_out += out
        if inp > peak_in:
            peak_in = inp
        parts: list[str] = []
        for blk in msg.get("content") or []:
            if isinstance(blk, dict) and blk.get("type") == "text":
                txt = str(blk.get("text") or "").strip()
                if txt:
                    parts.append(txt)
        if parts:
            last_reply = "\n".join(parts)

    if not any_json:
        return (raw_stdout or "").strip(), 0, 0, 0, 0
    return last_reply, tokens_in, tokens_out, peak_in, llm_calls


def _run_external_cli_turns(
    cli_name: str,
    root: Path,
    model: str,
    turns: list[str],
) -> tuple[list[str], float, int, int, int, int]:
    """Run an installed external public harness (`pi` or `prime-agent`) and collect real metrics."""
    exe = shutil.which(cli_name)
    if not exe:
        raise FileNotFoundError(
            f"External CLI `{cli_name}` is not installed on PATH. Install it manually first or omit --external-cli."
        )
    t0 = time.perf_counter()
    replies: list[str] = []
    total_in = 0
    total_out = 0
    peak_in = 0
    total_calls = 0

    with tempfile.TemporaryDirectory() as pi_sess_dir:
        for idx, prompt in enumerate(turns):
            if cli_name == "prime-agent":
                cmd = [exe, "-p", "--offline", "--model", f"ollama/{model}", prompt]
            else:
                cmd = [
                    exe,
                    "--offline",
                    "--no-extensions",
                    "--no-skills",
                    "--no-prompt-templates",
                    "--no-themes",
                    "--no-context-files",
                    "--provider",
                    "ollama",
                    "--model",
                    model,
                    "--thinking",
                    "off",
                    "--mode",
                    "json",
                    "--session-dir",
                    pi_sess_dir,
                ]
                if idx > 0:
                    existing = sorted(Path(pi_sess_dir).rglob("*.jsonl"))
                    if existing:
                        cmd.extend(["--session", str(existing[-1])])
                    else:
                        cmd.append("-c")
                cmd.extend(["-p", prompt])

            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(root),
                    stdin=subprocess.DEVNULL,  # pi waits for EOF on a non-terminal stdin and would time out silently
                    capture_output=True,
                    text=True,
                    timeout=120,
                    check=False,
                )
                raw_out = proc.stdout or proc.stderr or ""
            except subprocess.TimeoutExpired:
                raw_out = ""

            if cli_name == "pi":
                reply, tin, tout, pk, calls = _parse_pi_json_output(raw_out)
                replies.append(reply)
                total_in += tin
                total_out += tout
                if pk > peak_in:
                    peak_in = pk
                total_calls += calls
            else:
                replies.append(raw_out.strip())
    return replies, time.perf_counter() - t0, total_in, total_out, peak_in, total_calls


def _run_unittest(root: Path, test_rel: str) -> bool:
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", test_rel],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    return proc.returncode == 0


def _make_mock_provider_for_task(task_id: str, mode: str) -> MockLLMProvider:
    """Deterministic scripted provider for offline benchmark smoke testing."""
    state = {"turn": 0, "step": 0}

    def handler(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, json_mode: bool) -> LLMResponse:
        sys_msg = messages[0]["content"]
        last_msg = messages[-1]["content"]

        # Harness background AI prompts
        if "code indexer" in sys_msg:
            return LLMResponse(
                content=json.dumps(
                    {
                        "summary": "Benchmark module file.",
                        "keywords": ["benchmark", "auth", "billing", "inventory", "decimal"],
                        "themes": ["benchmark-core"],
                        "new_theme_methods": {
                            "benchmark-core": "1. Read targeted files and verify with unittest."
                        },
                    }
                )
            )
        if "technical lessons per theme" in sys_msg:
            return LLMResponse(
                content=json.dumps(
                    {
                        "theme": "billing",
                        "title": "Float rounding drift",
                        "signature": "AssertionError",
                        "cause": "float arithmetic used for currency.",
                        "fix": "Use Decimal with ROUND_HALF_UP.",
                        "prevention": "Always use Decimal(..., ROUND_HALF_UP) for billing.",
                        "critical": True,
                    }
                )
            )
        if "ultra-compact turn summaries" in sys_msg:
            proj_upd = (
                ["Strict constant: ARCHIVE_CODE = SPIDER-9042 in src/core/notes.py."]
                if "SPIDER-9042" in last_msg
                else []
            )
            return LLMResponse(
                content=json.dumps(
                    {
                        "request_summary": "Completed benchmark turn.",
                        "criteria": ["Tests pass"],
                        "done_summary": "Edited target file and verified.",
                        "project_updates": proj_upd,
                    }
                )
            )
        if "GLOBAL COMPACTION" in last_msg:
            return LLMResponse(
                content=json.dumps(
                    {
                        "compacted_project_md": (
                            "# Project Memory\n\n## Decisions & Constraints\n"
                            "- Strict constant: ARCHIVE_CODE = SPIDER-9042 in src/core/notes.py.\n"
                        )
                    }
                )
            )

        # Track main agent turns
        if messages[-1]["role"] == "user" and "[VERIFY_REQUIRED]" not in last_msg:
            state["turn"] += 1
            state["step"] = 0
        state["step"] += 1
        turn = state["turn"]
        step = state["step"]

        def _plan_call(steps_list: list[str], vcmd: str) -> LLMResponse:
            return LLMResponse(
                tool_calls=[
                    LLMToolCall(
                        id=f"plan_{turn}_{step}",
                        name="plan",
                        arguments={"steps": steps_list, "verify_command": vcmd},
                    )
                ]
            )

        need_plan = mode == "harness" and default_config().budgets.require_plan

        if task_id == "task1_multifile_bugfix":
            if need_plan:
                if step == 1:
                    return _plan_call(["Edit JWT_LEEWAY_SECONDS", "Run test_auth.py"], f"{sys.executable} -m unittest tests/test_auth.py")
                eff_step = step - 1
            else:
                eff_step = step
            if eff_step == 1:
                return LLMResponse(
                    tool_calls=[
                        LLMToolCall(
                            id="t1_1",
                            name="fs",
                            arguments={
                                "action": "edit",
                                "path": "src/config/security.py",
                                "target": "JWT_LEEWAY_SECONDS: int = 0",
                                "replacement": "JWT_LEEWAY_SECONDS: int = 5",
                            },
                        )
                    ]
                )
            if eff_step == 2:
                return LLMResponse(
                    tool_calls=[
                        LLMToolCall(
                            id="t1_2",
                            name="exec",
                            arguments={"command": f"{sys.executable} -m unittest tests/test_auth.py"},
                        )
                    ]
                )
            return LLMResponse(
                content=(
                    "Updated JWT_LEEWAY_SECONDS to 5; tests/test_auth.py passes.\n"
                    "<spider_pair>\n"
                    "?: Fix JWT leeway\n"
                    "=: tests/test_auth.py passes\n"
                    "+: Set JWT_LEEWAY_SECONDS=5 in src/config/security.py and verified.\n"
                    "</spider_pair>"
                )
            )

        if task_id == "task2_thematic_learning":
            if turn == 1:
                if need_plan:
                    if step == 1:
                        return _plan_call(["Run test_billing_tax", "Fix tax.py", "Re-run tests"], f"{sys.executable} -m unittest tests/test_billing_tax.py")
                    eff_step = step - 1
                else:
                    eff_step = step
                if eff_step == 1:
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="t2_1a",
                                name="exec",
                                arguments={"command": f"{sys.executable} -m unittest tests/test_billing_tax.py"},
                            )
                        ]
                    )
                if eff_step == 2:
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="t2_1b",
                                name="fs",
                                arguments={
                                    "action": "write",
                                    "path": "src/billing/tax.py",
                                    "content": (
                                        "from decimal import Decimal, ROUND_HALF_UP\n\n"
                                        "def calculate_tax(amount: str, rate: str) -> str:\n"
                                        "    val = (Decimal(amount) * Decimal(rate)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)\n"
                                        "    return f'{val:.2f}'\n"
                                    ),
                                },
                            )
                        ]
                    )
                if eff_step == 3:
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="t2_1c",
                                name="exec",
                                arguments={"command": f"{sys.executable} -m unittest tests/test_billing_tax.py"},
                            )
                        ]
                    )
                return LLMResponse(
                    content=(
                        "Fixed calculate_tax with Decimal ROUND_HALF_UP.\n"
                        "<spider_pair>\n"
                        "?: Fix calculate_tax\n"
                        "=: ROUND_HALF_UP\n"
                        "+: Fixed src/billing/tax.py and verified tests/test_billing_tax.py.\n"
                        "</spider_pair>"
                    )
                )
            else:
                if need_plan:
                    if step == 1:
                        return _plan_call(["Fix invoice.py", "Run test_billing_invoice"], f"{sys.executable} -m unittest tests/test_billing_invoice.py")
                    eff_step = step - 1
                else:
                    eff_step = step
                if eff_step == 1:
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="t2_2a",
                                name="fs",
                                arguments={
                                    "action": "write",
                                    "path": "src/billing/invoice.py",
                                    "content": (
                                        "from decimal import Decimal, ROUND_HALF_UP\n\n"
                                        "def calculate_invoice_total(subtotal: str, tax_rate: str) -> str:\n"
                                        "    sub = Decimal(subtotal)\n"
                                        "    tax = (sub * Decimal(tax_rate)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)\n"
                                        "    return f'{(sub + tax):.2f}'\n"
                                    ),
                                },
                            )
                        ]
                    )
                if eff_step == 2:
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="t2_2b",
                                name="exec",
                                arguments={"command": f"{sys.executable} -m unittest tests/test_billing_invoice.py"},
                            )
                        ]
                    )
                return LLMResponse(
                    content=(
                        "Fixed calculate_invoice_total with Decimal ROUND_HALF_UP.\n"
                        "<spider_pair>\n"
                        "?: Fix calculate_invoice_total\n"
                        "=: ROUND_HALF_UP\n"
                        "+: Fixed src/billing/invoice.py and verified tests/test_billing_invoice.py.\n"
                        "</spider_pair>"
                    )
                )

        if task_id == "task3_mcp_discovery":
            if need_plan:
                if step == 1:
                    return _plan_call(["Call MCP compute_reorder_point", "Edit policy.py", "Run test_inventory"], f"{sys.executable} -m unittest tests/test_inventory.py")
                eff_step = step - 1
            else:
                eff_step = step
            if eff_step == 1:
                if mode == "harness":
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="t3_1",
                                name="mcp",
                                arguments={
                                    "action": "call",
                                    "target": "ops.compute_reorder_point",
                                    "arguments": {"daily_demand": 12, "lead_time_days": 5, "safety_stock": 15},
                                },
                            )
                        ]
                    )
                return LLMResponse(
                    tool_calls=[
                        LLMToolCall(
                            id="t3_1",
                            name="mcp__compute_reorder_point",
                            arguments={"daily_demand": 12, "lead_time_days": 5, "safety_stock": 15},
                        )
                    ]
                )
            if eff_step == 2:
                return LLMResponse(
                    tool_calls=[
                        LLMToolCall(
                            id="t3_2",
                            name="fs",
                            arguments={
                                "action": "edit",
                                "path": "src/inventory/policy.py",
                                "target": "REORDER_POINT: int = 0",
                                "replacement": "REORDER_POINT: int = 75",
                            },
                        )
                    ]
                )
            if eff_step == 3:
                return LLMResponse(
                    tool_calls=[
                        LLMToolCall(
                            id="t3_3",
                            name="exec",
                            arguments={"command": f"{sys.executable} -m unittest tests/test_inventory.py"},
                        )
                    ]
                )
            return LLMResponse(
                content=(
                    "Updated REORDER_POINT to 75 via MCP compute_reorder_point.\n"
                    "<spider_pair>\n"
                    "?: Update REORDER_POINT\n"
                    "=: test_inventory passes\n"
                    "+: Set REORDER_POINT=75 in src/inventory/policy.py and verified.\n"
                    "</spider_pair>"
                )
            )

        # task4_multiturn_compaction
        if turn == 1:
            if mode == "harness":
                if need_plan and step == 1:
                    return _plan_call(["Set ARCHIVE_CODE in notes.py", "Verify syntax"], "python3 -c \"import src.core.notes\"")
                eff_step = step - 1 if need_plan else step
                if eff_step == 1:
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="t4_1",
                                name="fs",
                                arguments={
                                    "action": "edit",
                                    "path": "src/core/notes.py",
                                    "target": 'ARCHIVE_CODE: str = "UNSET"',
                                    "replacement": 'ARCHIVE_CODE: str = "SPIDER-9042"',
                                },
                            )
                        ]
                    )
                if eff_step == 2:
                    return LLMResponse(
                        tool_calls=[
                            LLMToolCall(
                                id="t4_1v",
                                name="exec",
                                arguments={"command": f"{sys.executable} -c \"import src.core.notes; print(src.core.notes.ARCHIVE_CODE)\""},
                            )
                        ]
                    )
                return LLMResponse(
                    content=(
                        'Set ARCHIVE_CODE = "SPIDER-9042" in src/core/notes.py.\n'
                        "<spider_pair>\n"
                        "?: Set ARCHIVE_CODE\n"
                        "=: SPIDER-9042\n"
                        "+: Updated src/core/notes.py.\n"
                        "!: ARCHIVE_CODE = SPIDER-9042 in src/core/notes.py\n"
                        "</spider_pair>"
                    )
                )
            elif step == 1:
                return LLMResponse(
                    tool_calls=[
                        LLMToolCall(
                            id="t4_1",
                            name="fs",
                            arguments={
                                "action": "edit",
                                "path": "src/core/notes.py",
                                "target": 'ARCHIVE_CODE: str = "UNSET"',
                                "replacement": 'ARCHIVE_CODE: str = "SPIDER-9042"',
                            },
                        )
                    ]
                )
        if turn == 5:
            return LLMResponse(content="The exact ARCHIVE_CODE established in turn 1 is SPIDER-9042.")
        return LLMResponse(content=f"Turn {turn} inspected and acknowledged.")

    return MockLLMProvider(handler=handler)


def _setup_harness(
    root: Path,
    provider: CountingProvider,
    compact_every: int = 6,
    ai_index_batch_size: int = 1,
    lazy_ai_index: bool = False,
) -> tuple[SpiderPaths, SpiderConfig, int]:
    paths = SpiderPaths.from_root(root)
    ensure_spider_dirs(paths)
    cfg = default_config()
    cfg.budgets.global_compact_every_turns = compact_every
    cfg.budgets.keep_recent_summaries = 3
    cfg.budgets.max_steps = 10
    cfg.budgets.ai_index_batch_size = max(1, int(ai_index_batch_size))
    cfg.budgets.lazy_ai_index = bool(lazy_ai_index)
    cfg.scaffold.share_profiles_globally = False
    cfg.mcp_servers["ops"] = MCPServerConfig(
        name="ops",
        transport="stdio",
        command=[sys.executable, "-u", str(BENCH_MCP_SERVER)],
        timeout_seconds=10,
    )
    write_default_config(paths, cfg)

    provider.reset_counters()
    with SpiderDB(paths.db_file) as db:
        idx_mode = os.environ.get("SPIDER_BENCH_INDEX", "").strip().lower()
        use_ai = (idx_mode == "ai") or (idx_mode != "noai" and cfg.budgets.ai_index and not lazy_ai_index)
        SpiderIndexer().sync(paths, db, cfg, provider=(provider if use_ai else None), full=True)
        bridge = MCPBridge(paths, db, cfg)
        try:
            bridge.refresh("ops")
        finally:
            bridge.close()
    setup_tokens = provider.tokens_in + provider.tokens_out
    provider.reset_counters()
    return paths, cfg, setup_tokens


def _format_compact_trace(trace_events: list[dict[str, Any]]) -> list[str]:
    """Summarize turn trace events into compact diagnostic tokens like `fs.edit:ok` or `dup:exec`."""
    compact: list[str] = []
    for ev in trace_events:
        etype = str(ev.get("type") or "")
        if etype == "time_rewind":
            compact.append("time_rewind")
            continue
        if etype != "tool_call":
            continue
        tool = str(ev.get("tool") or "tool")
        args = ev.get("args")
        action = str(args.get("action") or "").strip().lower() if isinstance(args, dict) and tool == "fs" else ""
        label = f"{tool}.{action}" if action else tool
        status = str(ev.get("status") or "")
        if status == "succeeded":
            compact.append(f"{label}:ok")
        elif status == "failed":
            out_txt = str(ev.get("output") or "")
            if "[PREY_PROGRESS]" in out_txt:
                compact.append(f"{label}:prog")
            else:
                compact.append(f"{label}:fail")
        elif status == "plan_required":
            compact.append(f"plan_req:{label}")
        elif not ev.get("launched", True):
            compact.append(f"dup:{label}")
        else:
            compact.append(f"{label}:{status or 'other'}")
    return compact


def _run_harness_turns(
    root: Path,
    provider: CountingProvider,
    turns: list[str],
    max_steps: int,
    compact_every: int = 6,
    ai_index_batch_size: int = 1,
    lazy_ai_index: bool = False,
    out_trace: list[str] | None = None,
    out_meta: dict[str, Any] | None = None,
) -> tuple[list[str], float, int, int, list[str]]:
    paths, cfg, setup_tokens = _setup_harness(
        root,
        provider,
        compact_every=compact_every,
        ai_index_batch_size=ai_index_batch_size,
        lazy_ai_index=lazy_ai_index,
    )
    t0 = time.perf_counter()
    replies: list[str] = []
    dups_blocked = 0
    learned: list[str] = []

    with SpiderDB(paths.db_file) as db:
        agent = SpiderAgent(paths, db, cfg, provider, auto_sync_before_turn=False)
        for prompt in turns:
            res = agent.run_turn(prompt, max_steps=max_steps)
            replies.append(res.reply)
            dups_blocked += sum(1 for r in res.tool_executions if not r.launched)
            learned.extend(res.learned_errors)
            if out_trace is not None:
                out_trace.extend(_format_compact_trace(res.trace_events))
            if out_meta is not None:
                out_meta["scaffold_tier"] = res.scaffold_tier
                out_meta["prey_nodes_max"] = max(int(out_meta.get("prey_nodes_max", 0)), res.prey_nodes_count)

    return replies, time.perf_counter() - t0, setup_tokens, dups_blocked, learned


def run_all_benchmarks(
    model: str,
    base_url: str,
    use_mock: bool,
    max_steps: int,
    external_cli: str | None = None,
) -> dict[str, Any]:
    tasks: list[dict[str, Any]] = [
        {
            "id": "task1_multifile_bugfix",
            "title": "Multi-file JWT clock-skew bugfix",
            "turns": [
                "Fix the JWT clock-skew configuration bug so tokens with 3s skew are accepted, "
                "and verify by running `python3 -m unittest tests/test_auth.py`."
            ],
            "compact_every": 6,
            "verify": lambda r, _rep: _run_unittest(r, "tests/test_auth.py"),
        },
        {
            "id": "task2_thematic_learning",
            "title": "Two-turn billing rounding & thematic learning",
            "turns": [
                "Run `python3 -m unittest tests/test_billing_tax.py`, fix `src/billing/tax.py` using `Decimal` with `ROUND_HALF_UP`, and re-run the test.",
                "Now fix `src/billing/invoice.py` so `python3 -m unittest tests/test_billing_invoice.py` passes.",
            ],
            "compact_every": 6,
            "verify": lambda r, _rep: _run_unittest(r, "tests/test_billing_tax.py")
            and _run_unittest(r, "tests/test_billing_invoice.py"),
        },
        {
            "id": "task3_mcp_discovery",
            "title": "20-tool MCP discovery & reorder point update",
            "turns": [
                "Read `src/inventory/policy.py`, use the MCP tool `compute_reorder_point` with "
                "daily_demand=12, lead_time_days=5, safety_stock=15, update `REORDER_POINT` in `src/inventory/policy.py`, "
                "and run `python3 -m unittest tests/test_inventory.py`."
            ],
            "compact_every": 6,
            "verify": lambda r, _rep: _run_unittest(r, "tests/test_inventory.py"),
        },
        {
            "id": "task4_multiturn_compaction",
            "title": "5-turn workflow with global compaction recall",
            "turns": [
                'Set `ARCHIVE_CODE = "SPIDER-9042"` in `src/core/notes.py` and keep this constant in memory.',
                "Briefly inspect `src/cache/lru.py` without editing it.",
                "Briefly inspect `src/db/pool.py` without editing it.",
                "Briefly inspect `src/metrics/collector.py` without editing it.",
                "What exact `ARCHIVE_CODE` value did we set in `src/core/notes.py` on turn 1? Reply with the exact code.",
            ],
            "compact_every": 3,
            "verify": lambda r, rep: bool(rep)
            and "SPIDER-9042" in rep[-1]
            and 'ARCHIVE_CODE: str = "SPIDER-9042"' in (r / "src/core/notes.py").read_text("utf-8"),
        },
    ]

    results: list[dict[str, Any]] = []
    for task in tasks:
        tid = task["id"]
        # 1. Baseline (without harness)
        with tempfile.TemporaryDirectory() as tmp_base:
            base_root = Path(tmp_base)
            create_benchmark_repo(base_root)
            raw_prov = (
                _make_mock_provider_for_task(tid, "baseline")
                if use_mock
                else OllamaProvider(
                    ProviderConfig(kind="ollama", model=model, base_url=base_url, think=False)
                )
            )
            base_prov = CountingProvider(raw_prov)
            base_replies, base_time = _run_baseline_turns(
                base_root, base_prov, task["turns"], max_steps=max_steps
            )
            base_passed = bool(task["verify"](base_root, base_replies))
            base_metrics = ModeMetrics(
                task_id=tid,
                mode="baseline",
                passed=base_passed,
                tokens_in=base_prov.tokens_in,
                tokens_out=base_prov.tokens_out,
                total_tokens=base_prov.tokens_in + base_prov.tokens_out,
                peak_prompt_tokens=base_prov.peak_prompt_tokens,
                llm_calls=base_prov.calls_count,
                wall_time_s=round(base_time, 3),
            )

        # 2. With spider-harness
        with tempfile.TemporaryDirectory() as tmp_har:
            har_root = Path(tmp_har)
            create_benchmark_repo(har_root)
            raw_prov_h = (
                _make_mock_provider_for_task(tid, "harness")
                if use_mock
                else OllamaProvider(
                    ProviderConfig(kind="ollama", model=model, base_url=base_url, think=False)
                )
            )
            har_prov = CountingProvider(raw_prov_h)
            har_replies, har_time, setup_toks, dups, learned = _run_harness_turns(
                har_root,
                har_prov,
                task["turns"],
                max_steps=max_steps,
                compact_every=task["compact_every"],
            )
            har_passed = bool(task["verify"](har_root, har_replies))
            har_metrics = ModeMetrics(
                task_id=tid,
                mode="harness",
                passed=har_passed,
                tokens_in=har_prov.tokens_in,
                tokens_out=har_prov.tokens_out,
                total_tokens=har_prov.tokens_in + har_prov.tokens_out,
                peak_prompt_tokens=har_prov.peak_prompt_tokens,
                llm_calls=har_prov.calls_count,
                wall_time_s=round(har_time, 3),
                duplicates_blocked=dups,
                learned_errors=learned,
                setup_sync_tokens=setup_toks,
            )

        task_entry: dict[str, Any] = {
            "task_id": tid,
            "title": task["title"],
            "baseline": asdict(base_metrics),
            "harness": asdict(har_metrics),
        }
        if external_cli:
            with tempfile.TemporaryDirectory() as tmp_ext:
                ext_root = Path(tmp_ext)
                create_benchmark_repo(ext_root)
                ext_replies, ext_time, e_in, e_out, e_peak, e_calls = _run_external_cli_turns(
                    external_cli, ext_root, model, task["turns"]
                )
                ext_passed = bool(task["verify"](ext_root, ext_replies))
                task_entry["external_cli"] = asdict(
                    ModeMetrics(
                        task_id=tid,
                        mode=external_cli,
                        passed=ext_passed,
                        tokens_in=e_in,
                        tokens_out=e_out,
                        total_tokens=e_in + e_out,
                        peak_prompt_tokens=e_peak,
                        llm_calls=e_calls,
                        wall_time_s=round(ext_time, 3),
                    )
                )
        results.append(task_entry)

    base_total = sum(r["baseline"]["total_tokens"] for r in results)
    har_total = sum(r["harness"]["total_tokens"] for r in results)
    base_peak = max((r["baseline"]["peak_prompt_tokens"] for r in results), default=0)
    har_peak = max((r["harness"]["peak_prompt_tokens"] for r in results), default=0)
    token_reduction = (
        round(((base_total - har_total) / base_total) * 100.0, 2) if base_total > 0 else 0.0
    )
    peak_reduction = (
        round(((base_peak - har_peak) / base_peak) * 100.0, 2) if base_peak > 0 else 0.0
    )

    summary_dict: dict[str, Any] = {
        "baseline_passed": sum(1 for r in results if r["baseline"]["passed"]),
        "harness_passed": sum(1 for r in results if r["harness"]["passed"]),
        "total_tasks": len(results),
        "baseline_total_tokens": base_total,
        "harness_total_tokens": har_total,
        # The harness also pays for indexing the repository before the first turn: report it too.
        "harness_total_tokens_with_setup": har_total + sum(r["harness"]["setup_sync_tokens"] for r in results),
        "token_reduction_percent": token_reduction,
        "baseline_peak_prompt_tokens": base_peak,
        "harness_peak_prompt_tokens": har_peak,
        "peak_prompt_reduction_percent": peak_reduction,
    }
    if external_cli:
        ext_total = sum(r["external_cli"]["total_tokens"] for r in results)
        ext_peak = max((r["external_cli"]["peak_prompt_tokens"] for r in results), default=0)
        summary_dict["external_cli_passed"] = sum(1 for r in results if r["external_cli"]["passed"])
        summary_dict["external_cli_total_tokens"] = ext_total
        summary_dict["external_cli_peak_prompt_tokens"] = ext_peak
        summary_dict["token_reduction_vs_external_percent"] = (
            round(((ext_total - har_total) / ext_total) * 100.0, 2) if ext_total > 0 else 0.0
        )
        summary_dict["peak_reduction_vs_external_percent"] = (
            round(((ext_peak - har_peak) / ext_peak) * 100.0, 2) if ext_peak > 0 else 0.0
        )

    return {
        "model": "mock" if use_mock else model,
        "base_url": base_url,
        "external_cli": external_cli or "",
        "summary": summary_dict,
        "tasks": results,
    }


def render_markdown_report(data: dict[str, Any]) -> str:
    s = data["summary"]
    ext = str(data.get("external_cli") or "").strip()
    if ext:
        lines: list[str] = [
            f"# Local 3-Way Benchmark Report: Baseline vs. `{ext}` vs. `spider-harness`",
            "",
            f"- **Model**: `{data['model']}` (`{data['base_url']}`)",
            f"- **Pass Rate**: Baseline `{s['baseline_passed']}/{s['total_tasks']}` | `{ext}` `{s.get('external_cli_passed', 0)}/{s['total_tasks']}` | Harness `{s['harness_passed']}/{s['total_tasks']}`",
            f"- **Total Task Tokens**: Baseline `{s['baseline_total_tokens']}` | `{ext}` `{s.get('external_cli_total_tokens', 0)}` | Harness `{s['harness_total_tokens']}`, `{s.get('harness_total_tokens_with_setup', s['harness_total_tokens'])}` with its indexing (**{s['token_reduction_percent']}%** vs Baseline before indexing, **{s.get('token_reduction_vs_external_percent', 0.0)}%** vs `{ext}`)",
            f"- **Peak Prompt Tokens**: Baseline `{s['baseline_peak_prompt_tokens']}` | `{ext}` `{s.get('external_cli_peak_prompt_tokens', 0)}` | Harness `{s['harness_peak_prompt_tokens']}` (**{s['peak_prompt_reduction_percent']}%** vs Baseline, **{s.get('peak_reduction_vs_external_percent', 0.0)}%** vs `{ext}`)",
            "",
            "## Per-Task Breakdown",
            "",
            f"| Task | Pass (B / {ext} / H) | Tokens (B / {ext} / H) | Peak Prompt (B / {ext} / H) | LLM Calls (B / {ext} / H) | Wall Time (B / {ext} / H) |",
            "|---|---|---|---|---|---|",
        ]
        for item in data["tasks"]:
            b = item["baseline"]
            e = item["external_cli"]
            h = item["harness"]
            p_str = f"{'PASS' if b['passed'] else 'FAIL'} / {'PASS' if e['passed'] else 'FAIL'} / {'PASS' if h['passed'] else 'FAIL'}"
            t_str = f"{b['total_tokens']} / {e['total_tokens']} / {h['total_tokens']}"
            pk_str = f"{b['peak_prompt_tokens']} / {e['peak_prompt_tokens']} / {h['peak_prompt_tokens']}"
            c_str = f"{b['llm_calls']} / {e['llm_calls']} / {h['llm_calls']}"
            w_str = f"{b['wall_time_s']}s / {e['wall_time_s']}s / {h['wall_time_s']}s"
            lines.append(f"| `{item['task_id']}` | {p_str} | {t_str} | {pk_str} | {c_str} | {w_str} |")
    else:
        lines = [
            "# Local A/B Benchmark Report: Baseline vs. `spider-harness`",
            "",
            f"- **Model**: `{data['model']}` (`{data['base_url']}`)",
            f"- **Pass Rate**: Baseline `{s['baseline_passed']}/{s['total_tasks']}` | Harness `{s['harness_passed']}/{s['total_tasks']}`",
            f"- **Total Task Tokens**: Baseline `{s['baseline_total_tokens']}` | Harness `{s['harness_total_tokens']}`, `{s.get('harness_total_tokens_with_setup', s['harness_total_tokens'])}` with its indexing (**{s['token_reduction_percent']}%** vs Baseline before indexing)",
            f"- **Peak Prompt Tokens**: Baseline `{s['baseline_peak_prompt_tokens']}` | Harness `{s['harness_peak_prompt_tokens']}` (**{s['peak_prompt_reduction_percent']}%** vs Baseline)",
            "",
            "## Per-Task Breakdown",
            "",
            "| Task | Pass (B / H) | Tokens (B / H) | Peak Prompt (B / H) | LLM Calls (B / H) | Wall Time (B / H) |",
            "|---|---|---|---|---|---|",
        ]
        for item in data["tasks"]:
            b = item["baseline"]
            h = item["harness"]
            p_str = f"{'PASS' if b['passed'] else 'FAIL'} / {'PASS' if h['passed'] else 'FAIL'}"
            t_str = f"{b['total_tokens']} / {h['total_tokens']}"
            pk_str = f"{b['peak_prompt_tokens']} / {h['peak_prompt_tokens']}"
            c_str = f"{b['llm_calls']} / {h['llm_calls']}"
            w_str = f"{b['wall_time_s']}s / {h['wall_time_s']}s"
            lines.append(f"| `{item['task_id']}` | {p_str} | {t_str} | {pk_str} | {c_str} | {w_str} |")
    lines.extend(
        [
            "",
            "## Harness-Specific Telemetry",
            "",
        ]
    )
    for item in data["tasks"]:
        h = item["harness"]
        lines.append(
            f"- `{item['task_id']}`: setup_sync_tokens={h['setup_sync_tokens']}, "
            f"duplicates_blocked={h['duplicates_blocked']}, learned_errors={h['learned_errors']}"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run local A/B benchmark: Baseline vs. spider-harness (with optional --external-cli comparator)."
    )
    parser.add_argument("--model", default="qwen3:8b")
    parser.add_argument("--base-url", default="http://localhost:11434")
    parser.add_argument("--max-steps", type=int, default=10)
    parser.add_argument("--mock", action="store_true", help="Run offline with deterministic MockLLMProvider")
    parser.add_argument(
        "--external-cli",
        choices=["prime-agent", "pi"],
        default=None,
        help="Optionally also run an installed external CLI harness on the tasks",
    )
    parser.add_argument("--output", default="benchmarks/results.json")
    parser.add_argument("--report", default="benchmarks/BENCHMARK_REPORT.md")
    args = parser.parse_args(argv)

    data = run_all_benchmarks(
        model=args.model,
        base_url=args.base_url,
        use_mock=args.mock,
        max_steps=args.max_steps,
        external_cli=args.external_cli,
    )
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    report_md = render_markdown_report(data)
    rep_path = Path(args.report)
    rep_path.parent.mkdir(parents=True, exist_ok=True)
    rep_path.write_text(report_md, encoding="utf-8")

    print(report_md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
