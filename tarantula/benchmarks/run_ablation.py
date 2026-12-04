#!/usr/bin/env python3
"""Held-out ablation benchmark for Tarantula (Piste 5): 4 unseen tasks, 4 arms, Fisher exact test.

All task identifiers and files here are kept strictly absent from `tests/`.
No paid APIs are called; `--check-oracles` validates every task offline at 0 cost.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime as _dt
import hashlib
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks import run_benchmark as rb  # noqa: E402
from spider_harness.agent import SpiderAgent  # noqa: E402
from spider_harness.config import (  # noqa: E402
    ProviderConfig,
    SpiderConfig,
    SpiderPaths,
    default_config,
    ensure_spider_dirs,
    write_default_config,
)
from spider_harness.db import SpiderDB  # noqa: E402
from spider_harness.indexer import SpiderIndexer  # noqa: E402
from spider_harness.llm import OllamaProvider  # noqa: E402


def _build_large_ini_parser() -> str:
    """Build a ~195-line INI reader module with two seeded bugs near lines 40 and 145."""
    helper_blocks: list[str] = [
        '"""Strict INI configuration reader with typed getters."""',
        "from __future__ import annotations",
        "",
        "from typing import Any",
        "",
        "",
        "def strip_inline_comment(raw_value: str) -> str:",
        '    """Remove unquoted `#` or `;` inline comments cleanly while keeping quoted hashes."""',
        '    in_quote: str | None = None',
        "    for idx, ch in enumerate(raw_value):",
        "        if ch in {'\"', \"'\"}:",
        "            in_quote = None if in_quote == ch else (ch if in_quote is None else in_quote)",
        "        elif ch in {'#', ';'} and in_quote is None:",
        "            return raw_value[:idx].rstrip()",
        "    return raw_value.strip()",
        "",
    ]
    # Bug 1: `_unquote` strips only double quotes and fails on single quotes + whitespace
    helper_blocks.extend(
        [
            "def unquote_value(raw_value: str) -> str:",
            '    """Strip matching surrounding single or double quotes after trimming outer spaces."""',
            "    cleaned = raw_value.strip()",
            '    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] == \'"\':',
            "        return cleaned[1:-1]",
            "    return cleaned",
            "",
        ]
    )
    for k in range(1, 22):
        helper_blocks.extend(
            [
                f"def coerce_slot_{k}(mapping: dict[str, str], key: str, default: int = {k}) -> int:",
                f'    """Read integer slot `{k}` with fallback default {k}."""',
                "    raw = mapping.get(key)",
                "    if raw is None or raw == '':",
                "        return default",
                "    return int(raw)",
                "",
            ]
        )
    # Bug 2: `parse_ini` fails to normalize section names with surrounding spaces (e.g. `[ database ]`)
    helper_blocks.extend(
        [
            "def parse_ini(text: str) -> dict[str, dict[str, Any]]:",
            '    """Parse INI text into nested section -> key -> value dictionaries."""',
            '    sections: dict[str, dict[str, Any]] = {"DEFAULT": {}}',
            '    current = "DEFAULT"',
            "    for raw_line in text.splitlines():",
            "        line = raw_line.strip()",
            "        if not line or line.startswith(('#', ';')):",
            "            continue",
            "        if line.startswith('[') and line.endswith(']'):",
            "            current = line[1:-1]",
            "            sections.setdefault(current, {})",
            "            continue",
            "        if '=' not in line:",
            "            continue",
            "        key, val = line.split('=', 1)",
            "        clean_val = unquote_value(strip_inline_comment(val))",
            "        sections[current][key.strip()] = clean_val",
            "    return sections",
            "",
        ]
    )
    return "\n".join(helper_blocks)


ABLATION_TASKS: dict[str, dict[str, Any]] = {
    "ab1_ledger_reconcile": {
        "files": {
            "src/ledger/__init__.py": "",
            "src/ledger/policy.py": (
                '"""Transfer fee policy rules."""\n\n'
                "MINIMUM_FEE = 1.50\n"
                "RATE_PERCENT = 2.0\n\n\n"
                "def transfer_fee(amount: float) -> float:\n"
                '    """Return `RATE_PERCENT` of `amount`, rounded to cents, never below `MINIMUM_FEE`."""\n'
                "    if amount <= 0:\n"
                "        return 0.0\n"
                "    computed = round(amount * RATE_PERCENT / 100.0, 2)\n"
                "    if computed > MINIMUM_FEE:\n"
                "        return MINIMUM_FEE\n"
                "    return computed\n"
            ),
            "src/ledger/accounts.py": (
                '"""Account balance transfer operations."""\n\n'
                "from src.ledger.policy import transfer_fee\n\n\n"
                "def execute_transfer(balances: dict[str, float], src: str, dst: str, amount: float) -> float:\n"
                '    """Move `amount` + `transfer_fee(amount)` from `src` to `dst`."""\n'
                "    if amount <= 0:\n"
                '        raise ValueError("amount must be positive")\n'
                "    fee = transfer_fee(amount)\n"
                "    total_debit = amount + fee\n"
                "    if balances.get(src, 0.0) <= total_debit:\n"
                '        raise ValueError("insufficient funds")\n'
                "    balances[src] = round(balances[src] - total_debit, 2)\n"
                "    balances[dst] = round(balances.get(dst, 0.0) + amount, 2)\n"
                "    return fee\n"
            ),
            "tests/test_ledger.py": (
                "import unittest\n"
                "from src.ledger.accounts import execute_transfer\n"
                "from src.ledger.policy import transfer_fee\n\n\n"
                "class TestLedger(unittest.TestCase):\n"
                "    def test_large_transfer_fee_scales(self):\n"
                "        self.assertEqual(transfer_fee(200.0), 4.0)\n\n"
                "    def test_small_transfer_uses_minimum_fee(self):\n"
                "        self.assertEqual(transfer_fee(20.0), 1.50)\n\n"
                "    def test_exact_balance_transfer_succeeds(self):\n"
                '        bals = {"alice": 102.0, "bob": 10.0}\n'
                '        fee = execute_transfer(bals, "alice", "bob", 100.0)\n'
                "        self.assertEqual(fee, 2.0)\n"
                '        self.assertEqual(bals["alice"], 0.0)\n'
                '        self.assertEqual(bals["bob"], 110.0)\n\n\n'
                'if __name__ == "__main__":\n'
                "    unittest.main()\n"
            ),
        },
        "turns": [
            "`python3 -m unittest tests/test_ledger.py` fails. Fix the bugs in `src/ledger/` and re-run the test until all tests pass."
        ],
        "verify_cmd": f"{sys.executable} -m unittest tests/test_ledger.py",
        "oracle_edits": {
            "src/ledger/policy.py": ("if computed > MINIMUM_FEE:", "if computed < MINIMUM_FEE:"),
            "src/ledger/accounts.py": ("if balances.get(src, 0.0) <= total_debit:", "if balances.get(src, 0.0) < total_debit:"),
        },
    },
    "ab2_ini_parser_large": {
        "files": {
            "src/iniparse/__init__.py": "",
            "src/iniparse/reader.py": _build_large_ini_parser(),
            "tests/test_iniparse.py": (
                "import unittest\n"
                "from src.iniparse.reader import parse_ini\n\n\n"
                "class TestIniParse(unittest.TestCase):\n"
                "    def test_single_quoted_value_unquoted(self):\n"
                "        parsed = parse_ini(\"[auth]\\ntoken = 'abc#123' # trailing\\n\")\n"
                '        self.assertEqual(parsed["auth"]["token"], "abc#123")\n\n'
                "    def test_section_whitespace_trimmed(self):\n"
                '        parsed = parse_ini("[  storage  ]\\npath = /var/data\\n")\n'
                '        self.assertEqual(parsed["storage"]["path"], "/var/data")\n\n\n'
                'if __name__ == "__main__":\n'
                "    unittest.main()\n"
            ),
        },
        "turns": [
            "`python3 -m unittest tests/test_iniparse.py` fails. Fix `src/iniparse/reader.py` and re-run `python3 -m unittest tests/test_iniparse.py`."
        ],
        "verify_cmd": f"{sys.executable} -m unittest tests/test_iniparse.py",
        "oracle_edits": {
            "src/iniparse/reader.py": [
                ("cleaned[0] == '\"'", "cleaned[0] in {'\"', \"'\"}"),
                ("current = line[1:-1]", "current = line[1:-1].strip()"),
            ],
        },
    },
    "ab3_multiturn_session": {
        "files": {
            "src/slugger/__init__.py": "",
            "src/slugger/normalize.py": (
                '"""URL slug generator."""\n\n'
                "import re\n\n\n"
                "def build_slug(title: str, max_len: int = 0) -> str:\n"
                '    """Lowercase ASCII slug with single hyphens and optional max_len."""\n'
                '    s = re.sub(r"[^a-z0-9]+", "-", title.lower())\n'
                "    return s\n"
            ),
            "tests/test_slugger.py": (
                "import unittest\n"
                "from src.slugger.normalize import build_slug\n\n\n"
                "class TestSlugger(unittest.TestCase):\n"
                "    def test_trims_outer_hyphens(self):\n"
                '        self.assertEqual(build_slug("  Hello, World!  "), "hello-world")\n\n\n'
                'if __name__ == "__main__":\n'
                "    unittest.main()\n"
            ),
        },
        "turns": [
            "`python3 -m unittest tests/test_slugger.py` fails: strip leading/trailing hyphens in `src/slugger/normalize.py` and verify.",
            "In `src/slugger/normalize.py`, support `max_len > 0` by truncating without leaving a trailing hyphen, and add a test for it in `tests/test_slugger.py`.",
            "Update `build_slug` in `src/slugger/normalize.py` to accept `drop_words: set[str] | None = None` removing matching tokens before truncating, add a test in `tests/test_slugger.py`, and run all tests.",
        ],
        "verify_cmd": f"{sys.executable} -m unittest tests/test_slugger.py",
        "oracle_edits": {
            "src/slugger/normalize.py": (
                "def build_slug(title: str, max_len: int = 0) -> str:\n"
                '    """Lowercase ASCII slug with single hyphens and optional max_len."""\n'
                '    s = re.sub(r"[^a-z0-9]+", "-", title.lower())\n'
                "    return s",
                "def build_slug(title: str, max_len: int = 0, drop_words: set[str] | None = None) -> str:\n"
                '    """Lowercase ASCII slug with single hyphens and optional max_len."""\n'
                '    parts = [p for p in re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-").split("-") if p]\n'
                "    if drop_words:\n"
                "        low_drop = {w.lower() for w in drop_words}\n"
                "        parts = [p for p in parts if p not in low_drop]\n"
                '    s = "-".join(parts)\n'
                "    if max_len > 0 and len(s) > max_len:\n"
                '        s = s[:max_len].rstrip("-")\n'
                "    return s",
            ),
        },
    },
    "ab4_node_interval_merge": {
        "files": {
            "src/intervals.mjs": (
                "/** Merge overlapping closed numeric intervals `[start, end]`. */\n"
                "export function mergeIntervals(ranges) {\n"
                "  if (!Array.isArray(ranges) || ranges.length === 0) {\n"
                "    return [];\n"
                "  }\n"
                "  const sorted = ranges.map((r) => [r[0], r[1]]);\n"
                "  const out = [sorted[0]];\n"
                "  for (let i = 1; i < sorted.length; i += 1) {\n"
                "    const [start, end] = sorted[i];\n"
                "    const last = out[out.length - 1];\n"
                "    if (start < last[1]) {\n"
                "      last[1] = Math.max(last[1], end);\n"
                "    } else {\n"
                "      out.push([start, end]);\n"
                "    }\n"
                "  }\n"
                "  return out;\n"
                "}\n"
            ),
            "tests/intervals.test.mjs": (
                "import test from 'node:test';\n"
                "import assert from 'node:assert/strict';\n"
                "import { mergeIntervals } from '../src/intervals.mjs';\n\n"
                "test('merges_unsorted_and_touching_intervals', () => {\n"
                "  const res = mergeIntervals([[5, 8], [1, 3], [3, 5], [10, 12]]);\n"
                "  assert.deepEqual(res, [[1, 8], [10, 12]]);\n"
                "});\n"
            ),
        },
        "turns": [
            "`node --test tests/intervals.test.mjs` fails. Fix `src/intervals.mjs` and re-run `node --test tests/intervals.test.mjs`."
        ],
        "verify_cmd": "node --test tests/intervals.test.mjs",
        "oracle_edits": {
            "src/intervals.mjs": [
                (
                    "const sorted = ranges.map((r) => [r[0], r[1]]);",
                    "const sorted = ranges.map((r) => [r[0], r[1]]).sort((a, b) => a[0] - b[0] || a[1] - b[1]);",
                ),
                ("if (start < last[1]) {", "if (start <= last[1]) {"),
            ],
        },
    },
}


def ablation_fingerprint() -> str:
    """Return deterministic SHA-256 fingerprint of all held-out ablation files & prompts."""
    payload = {
        tid: {"files": spec["files"], "turns": spec["turns"], "verify_cmd": spec["verify_cmd"]}
        for tid, spec in sorted(ABLATION_TASKS.items())
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def fisher_exact_two_sided(a_pass: int, a_total: int, b_pass: int, b_total: int) -> float:
    """Pure-stdlib two-sided Fisher exact test p-value for a 2x2 table."""
    a_fail = max(0, a_total - a_pass)
    b_fail = max(0, b_total - b_pass)
    row1 = a_pass + b_pass
    col1 = a_total
    col2 = b_total
    n = col1 + col2
    if n == 0:
        return 1.0

    def _prob(x: int) -> float:
        return (math.comb(col1, x) * math.comb(col2, row1 - x)) / math.comb(n, row1)

    p_obs = _prob(a_pass)
    lo = max(0, row1 - col2)
    hi = min(col1, row1)
    return min(1.0, sum(_prob(x) for x in range(lo, hi + 1) if _prob(x) <= p_obs + 1e-12))


def _prepare_task_dir(root: Path, task_id: str) -> None:
    for rel, content in ABLATION_TASKS[task_id]["files"].items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")


def _run_verify_cmd(root: Path, cmd: str) -> tuple[bool, str]:
    proc = subprocess.run(
        cmd,
        cwd=str(root),
        shell=True,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    return proc.returncode == 0, out.strip()


def check_all_oracles() -> tuple[bool, list[str]]:
    """Verify at 0 LLM cost that untouched repos fail tests and oracle fixes pass them."""
    report_lines: list[str] = [f"ablation_fingerprint={ablation_fingerprint()}"]
    all_ok = True
    for tid, spec in ABLATION_TASKS.items():
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _prepare_task_dir(root, tid)
            ok_before, out_before = _run_verify_cmd(root, spec["verify_cmd"])
            for rel, patch in spec["oracle_edits"].items():
                fp = root / rel
                buf = fp.read_text(encoding="utf-8")
                patches = patch if isinstance(patch, list) else [patch]
                for target, repl in patches:
                    if target not in buf:
                        all_ok = False
                        report_lines.append(f"[ERROR] {tid}: oracle target missing in {rel}")
                    buf = buf.replace(target, repl, 1)
                fp.write_text(buf, encoding="utf-8")
            ok_after, out_after = _run_verify_cmd(root, spec["verify_cmd"])
            row_ok = (not ok_before) and ok_after
            if not row_ok:
                all_ok = False
            report_lines.append(
                f"{tid}: untouched={'PASS' if ok_before else 'FAIL'} oracle={'PASS' if ok_after else 'FAIL'}"
                + (f"\n  oracle_err={out_after[:200]}" if not ok_after else "")
                + (f"\n  untouched_out={out_before[:200]}" if ok_before else "")
            )
    return all_ok, report_lines


GATEWAY_TOKEN_ENV = "SPIDER_GATEWAY_TOKEN"  # the gateway's own token, not a service credential


def provider_base_url(provider_kind: str, base_url: str, run_label: str) -> str:
    """Local server URL as given; for the gateway, one path per pass so that the ledger tells them apart."""
    if provider_kind == "anthropic":
        return f"{base_url.rstrip('/')}/r/{run_label}/v1"
    return base_url


def make_provider(provider_kind: str, model: str, base_url: str, run_label: str) -> Any:
    if provider_kind == "anthropic":
        from spider_harness.llm import AnthropicProvider  # noqa: PLC0415

        return AnthropicProvider(ProviderConfig(
            kind="anthropic", model=model, base_url=provider_base_url(provider_kind, base_url, run_label),
            api_key_env=GATEWAY_TOKEN_ENV,
        ))
    return OllamaProvider(
        ProviderConfig(kind="ollama", model=model, base_url=base_url, api_key_env="", timeout_seconds=120, think=False),
        name="ollama",
    )


R4_EXPECTED_BRANCH = "audit-fixes"
R4_PASS_TIMEOUT_S = 900  # one pass of the reference arm, indexing included


def check_r4_checkout(r4_root: Path, allow_any_branch: bool = False) -> str:
    """Return the branch the R4 checkout is on, read from `.git/HEAD` (no git command, nothing written).

    The reference arm is only meaningful on the audited branch: on another one it would silently
    measure a different program.
    """
    if not (r4_root / "spider_harness").is_dir():
        raise ValueError(f"--r4-root has no `spider_harness` package: {r4_root}")
    head_file = r4_root / ".git" / "HEAD"
    branch = ""
    try:
        head = head_file.read_text(encoding="utf-8").strip()
        branch = head.rsplit("/", 1)[-1] if head.startswith("ref:") else f"detached:{head[:12]}"
    except OSError:
        branch = "unknown"
    if branch != R4_EXPECTED_BRANCH and not allow_any_branch:
        raise ValueError(
            f"--r4-root is on `{branch}`, expected `{R4_EXPECTED_BRANCH}`. "
            "Check it out there, or pass --r4-any-branch to measure it as it is."
        )
    return branch


def package_fingerprint(root: Path) -> str:
    """SHA-256 (first 16 hex digits) of `spider_harness/*.py` under `root`, files taken in name order."""
    digest = hashlib.sha256()
    for fp in sorted((root / "spider_harness").glob("*.py")):
        digest.update(fp.read_bytes())
    return digest.hexdigest()[:16]


def freeze_reference(r4_root: Path, dest: Path) -> tuple[Path, str]:
    """Copy the reference package once, before the first pass, and return `(frozen_root, fingerprint)`.

    A checkout can change while a series runs (another session committing on the same branch did
    exactly that on 2026-12-01, turning the last 60 passes of a 100-pass R4 arm into R5 passes).
    Every pass of the reference arm therefore runs from this frozen copy, never from the checkout.
    """
    frozen = dest / "reference"
    shutil.copytree(r4_root / "spider_harness", frozen / "spider_harness",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    return frozen, package_fingerprint(frozen)


def r4_subprocess_env(spider_home: str) -> dict[str, str]:
    """Environment of the reference arm: no bytecode written into the checkout, no real `~/.spider`."""
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["SPIDER_HOME"] = spider_home
    return env


def build_r4_script(
    *,
    root: Path,
    r4_root: Path,
    model: str,
    base_url: str,
    max_steps: int,
    sync_lazy: bool,
    turns: list[str],
    provider_kind: str = "ollama",
    run_label: str = "r4",
    sandbox_ro_paths: tuple[str, ...] = (),
) -> str:
    """Source of the reference-arm subprocess (built apart so that a test can compile it)."""
    spec = {"turns": list(turns)}
    if provider_kind == "anthropic":
        prov_import = "from spider_harness.llm import AnthropicProvider"
        prov_expr = (
            f"AnthropicProvider(ProviderConfig(kind=\"anthropic\", model={model!r}, "
            f"base_url={provider_base_url(provider_kind, base_url, run_label)!r}, api_key_env={GATEWAY_TOKEN_ENV!r}))"
        )
    else:
        prov_import = "from spider_harness.llm import OllamaProvider"
        prov_expr = (
            f"OllamaProvider(ProviderConfig(kind=\"ollama\", model={model!r}, base_url={base_url!r}, "
            f"api_key_env=\"\", timeout_seconds=120, think=False), name=\"ollama\")"
        )
    return f"""
import json, sys, time
sys.path.insert(0, {str(r4_root)!r})
from spider_harness.agent import SpiderAgent
from spider_harness.config import ProviderConfig, SpiderPaths, default_config, ensure_spider_dirs, write_default_config
from spider_harness.db import SpiderDB
from spider_harness.indexer import SpiderIndexer
{prov_import}

root = {str(root)!r}
paths = SpiderPaths.from_root(root)
ensure_spider_dirs(paths)
cfg = default_config(default_provider="ollama", model_override={model!r})
cfg.budgets.max_steps = {int(max_steps)}
cfg.exec_policy.sandbox_ro_paths = list(cfg.exec_policy.sandbox_ro_paths) + {list(sandbox_ro_paths)!r}
write_default_config(paths, cfg)
prov = {prov_expr}
t0 = time.monotonic()
with SpiderDB(paths.db_file) as db:
    # Same index conditions as the other arms: with --sync-lazy they index without the model, so does R4.
    SpiderIndexer().sync(paths, db, cfg, provider={"None" if sync_lazy else "prov"}, full=True)
    agent = SpiderAgent(paths, db, cfg, prov, auto_sync_before_turn=False)
    turns = [agent.run_turn(p, max_steps={int(max_steps)}) for p in {spec["turns"]!r}]
print(json.dumps({{
    "tokens": sum(r.tokens_in + r.tokens_out for r in turns),
    "wall": round(time.monotonic() - t0, 2),
    "verified_turns": [r.verified for r in turns],
}}))
"""


def _run_r4_ref_once(
    *,
    task_id: str,
    model: str,
    base_url: str,
    max_steps: int,
    sync_lazy: bool,
    sync_batch: int,
    r4_root: Path,
    provider_kind: str = "ollama",
    run_label: str = "r4",
    sandbox_ro_paths: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Run one trial in an isolated subprocess against an external R4 checkout (e.g. spider-harness)."""
    spec = ABLATION_TASKS[task_id]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _prepare_task_dir(root, task_id)
        script = build_r4_script(
            root=root, r4_root=r4_root, model=model, base_url=base_url,
            max_steps=max_steps, sync_lazy=sync_lazy, turns=list(spec["turns"]),
            provider_kind=provider_kind, run_label=run_label, sandbox_ro_paths=sandbox_ro_paths,
        )
        with tempfile.TemporaryDirectory() as r4_home:
            proc = subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                timeout=R4_PASS_TIMEOUT_S,
                check=False,
                env=r4_subprocess_env(r4_home),
            )
        if proc.returncode != 0:
            raise RuntimeError(f"r4_ref subprocess exited {proc.returncode}: {(proc.stderr or '').strip()[-300:]}")
        info = json.loads(proc.stdout.strip().splitlines()[-1])
        if len(spec["turns"]) == 1:
            for rel, content in spec["files"].items():
                if Path(rel).name.startswith("test_") or ".test." in rel:
                    (root / rel).write_text(content, encoding="utf-8")
        passed, _ = _run_verify_cmd(root, spec["verify_cmd"])
        return {
            "task": task_id,
            "arm": "r4_ref",
            "passed": bool(passed),
            "tokens": int(info["tokens"]),
            "tokens_with_setup": int(info["tokens"]),
            "llm_calls": 0,
            "wall": float(info["wall"]),
            "tiers": ["r4"],
            "verified_turns": info["verified_turns"],
        }


def _run_arm_once(
    *,
    task_id: str,
    arm: str,
    model: str,
    base_url: str,
    max_steps: int,
    sync_lazy: bool,
    sync_batch: int,
    r4_root: Path | None = None,
    provider_kind: str = "ollama",
    run_label: str = "pass",
    sandbox_ro_paths: tuple[str, ...] = (),
) -> dict[str, Any]:
    if arm == "r4_ref":
        if r4_root is None:
            raise ValueError("--r4-root is required when using arm `r4_ref`")
        return _run_r4_ref_once(
            task_id=task_id,
            model=model,
            base_url=base_url,
            max_steps=max_steps,
            sync_lazy=sync_lazy,
            sync_batch=sync_batch,
            r4_root=r4_root,
            provider_kind=provider_kind,
            run_label=run_label,
            sandbox_ro_paths=sandbox_ro_paths,
        )
    spec = ABLATION_TASKS[task_id]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _prepare_task_dir(root, task_id)
        provider = rb.CountingProvider(make_provider(provider_kind, model, base_url, run_label))
        paths = SpiderPaths.from_root(root)
        ensure_spider_dirs(paths)
        cfg: SpiderConfig = default_config(default_provider=provider_kind, model_override=model)
        cfg.budgets.max_steps = max_steps
        cfg.budgets.lazy_ai_index = bool(sync_lazy)
        cfg.budgets.ai_index_batch_size = max(1, int(sync_batch))
        cfg.scaffold.share_profiles_globally = False
        if sandbox_ro_paths:
            cfg.exec_policy.sandbox_ro_paths = [*cfg.exec_policy.sandbox_ro_paths, *sandbox_ro_paths]
        if arm == "no_prey":
            cfg.prey.enabled = False
        elif arm == "fixed_standard":
            cfg.scaffold.mode = "standard"
        elif arm == "fixed_minimal":
            cfg.scaffold.mode = "minimal"
        elif arm == "fixed_guided":
            cfg.scaffold.mode = "guided"
        write_default_config(paths, cfg)

        t0 = time.monotonic()
        with SpiderDB(paths.db_file) as db:
            SpiderIndexer().sync(paths, db, cfg, provider=provider, full=not sync_lazy)
            setup_toks = provider.tokens_in + provider.tokens_out
            provider.reset_counters()
            agent = SpiderAgent(paths, db, cfg, provider, auto_sync_before_turn=False)
            turn_results = [agent.run_turn(prompt, max_steps=max_steps) for prompt in spec["turns"]]
        wall = time.monotonic() - t0
        passed, _ = _run_verify_cmd(root, spec["verify_cmd"])
        # Restore pristine shipped test file if single-turn fix task
        if len(spec["turns"]) == 1:
            for rel, content in spec["files"].items():
                if Path(rel).name.startswith("test_") or ".test." in rel:
                    (root / rel).write_text(content, encoding="utf-8")
            passed, _ = _run_verify_cmd(root, spec["verify_cmd"])

        run_toks = sum(r.tokens_in + r.tokens_out for r in turn_results)
        return {
            "task": task_id,
            "arm": arm,
            "passed": bool(passed),
            "tokens": int(run_toks),
            "tokens_with_setup": int(run_toks + setup_toks),
            "llm_calls": int(provider.calls_count),
            "wall": round(wall, 2),
            "tiers": [r.scaffold_tier for r in turn_results],
            "verified_turns": [r.verified for r in turn_results],
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check-oracles", action="store_true", help="Offline check that untouched=FAIL & oracle=PASS")
    parser.add_argument("--model", default="qwen3:8b")
    parser.add_argument("--base-url", default="http://localhost:11434",
                        help="Local model server, or the gateway URL printed by benchmarks/claude_gateway.py")
    parser.add_argument("--provider", choices=("ollama", "anthropic"), default="ollama",
                        help="`anthropic` goes through the capped local gateway; its token is read from "
                             f"${GATEWAY_TOKEN_ENV}")
    parser.add_argument("--sandbox-ro-path", action="append", default=[],
                        help="Directory made visible (read-only) inside the exec sandbox of EVERY arm, e.g. where a "
                             "test runner really lives when it is reached through a symlink. Repeatable")
    parser.add_argument("--jobs", type=int, default=1,
                        help="Passes run at the same time (keep 1 for a local model with a single slot)")
    parser.add_argument("--arms", default="tarantula,no_prey,fixed_minimal,fixed_guided", help="Comma list of arms")
    parser.add_argument("--tasks", default="all", help="`all` or comma list of task IDs")
    parser.add_argument("--repeat", type=int, default=10)
    parser.add_argument("--r4-root", default="", help="Path to the R4 checkout for the optional `r4_ref` arm (nothing is written there)")
    parser.add_argument("--r4-any-branch", action="store_true", help=f"Accept an R4 checkout that is not on `{R4_EXPECTED_BRANCH}`")
    parser.add_argument("--ref-name", default="r4_ref",
                        help="Name written in the results for the reference arm (ask for it as `r4_ref` in --arms)")
    parser.add_argument("--ref-fingerprint", default="",
                        help="Refuse to start unless the reference package has this fingerprint (see package_fingerprint)")
    parser.add_argument("--max-crashes", type=int, default=0,
                        help="Stop the series after this many crashed passes (0 = a fifth of the planned passes)")
    parser.add_argument("--max-steps", type=int, default=10)
    parser.add_argument("--sync-lazy", action="store_true")
    parser.add_argument("--sync-batch", type=int, default=6)
    parser.add_argument("--out-dir", default="benchmarks/results")
    parser.add_argument("--label", default="ablation")
    args = parser.parse_args(argv)

    if args.check_oracles:
        ok, lines = check_all_oracles()
        for ln in lines:
            print(ln)
        return 0 if ok else 1

    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    tasks = list(ABLATION_TASKS) if args.tasks == "all" else [t.strip() for t in args.tasks.split(",") if t.strip()]
    r4_root = Path(args.r4_root).resolve() if str(args.r4_root).strip() else None
    r4_branch = ""
    ref_fingerprint = ""
    frozen_holder: tempfile.TemporaryDirectory[str] | None = None
    if "r4_ref" in arms:
        if r4_root is None:
            parser.error("--r4-root is required when using arm `r4_ref`")
        try:
            r4_branch = check_r4_checkout(r4_root, allow_any_branch=args.r4_any_branch)
        except ValueError as exc:
            parser.error(str(exc))
        frozen_holder = tempfile.TemporaryDirectory(prefix="ablation-ref-")
        r4_root, ref_fingerprint = freeze_reference(r4_root, Path(frozen_holder.name))
        if args.ref_fingerprint and args.ref_fingerprint != ref_fingerprint:
            parser.error(f"reference package is `{ref_fingerprint}`, expected `{args.ref_fingerprint}`")

    # Counting rule, fixed before any run: a pass that crashes (timeout, server error, exception) is a
    # FAILED pass, flagged `crashed`, and reported in its own column. It is never silently dropped or
    # re-run. Too many crashes mean the measure is about the machine, not the harness: the series stops.
    planned = args.repeat * len(tasks) * len(arms)
    max_crashes = args.max_crashes if args.max_crashes > 0 else max(3, planned // 5)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{_dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{args.label}"
    cells_path = out_dir / f"{stem}-cells.jsonl"
    runs: list[dict[str, Any]] = []
    crashes = 0
    stopped_early = False
    if args.provider == "anthropic" and not os.environ.get(GATEWAY_TOKEN_ENV, "").strip():
        parser.error(f"--provider anthropic needs the gateway token in ${GATEWAY_TOKEN_ENV}")
    plan: list[tuple[int, str, str]] = []
    for rep in range(args.repeat):
        ordered_arms = arms[rep % len(arms) :] + arms[: rep % len(arms)]
        for tid in tasks:
            for arm in ordered_arms:
                plan.append((rep + 1, tid, arm))

    lock = threading.Lock()
    stop = threading.Event()

    def one_pass(rep_no: int, tid: str, arm: str) -> dict[str, Any] | None:
        if stop.is_set():
            return None  # the series was stopped: passes not started are not passes
        run_label = f"{args.label}.{arm}.{tid}.r{rep_no}"[:80]
        t0 = time.monotonic()
        try:
            rec = _run_arm_once(
                task_id=tid,
                arm=arm,
                model=args.model,
                base_url=args.base_url,
                max_steps=args.max_steps,
                sync_lazy=args.sync_lazy,
                sync_batch=args.sync_batch,
                r4_root=r4_root,
                provider_kind=args.provider,
                run_label=run_label,
                sandbox_ro_paths=tuple(args.sandbox_ro_path),
            )
        except Exception as exc:  # noqa: BLE001 - one broken pass must not cost the whole series
            rec = {
                "task": tid, "arm": arm, "passed": False, "crashed": True,
                "error": f"{type(exc).__name__}: {exc}"[:400],
                "tokens": 0, "tokens_with_setup": 0, "llm_calls": 0,
                "wall": round(time.monotonic() - t0, 2), "tiers": [], "verified_turns": [],
            }
        rec["rep"] = rep_no
        rec["label"] = run_label
        if arm == "r4_ref":
            rec["arm"] = args.ref_name
        return rec

    def record(rec: dict[str, Any]) -> None:
        nonlocal crashes, stopped_early
        with lock:
            runs.append(rec)
            if rec.get("crashed"):
                crashes += 1
            with cells_path.open("a", encoding="utf-8") as fh:  # on disk at once: an interruption loses nothing
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            status = "CRASH" if rec.get("crashed") else ("PASS" if rec["passed"] else "FAIL")
            print(
                f"[{rec['rep']}/{args.repeat}] {rec['task']:24s} {rec['arm']:15s} "
                f"{status} tok={rec['tokens']} wall={rec['wall']:.1f}s",
                flush=True,
            )
            if crashes >= max_crashes:
                stopped_early = True
                stop.set()

    jobs = max(1, int(args.jobs))
    if jobs == 1:
        for item in plan:
            rec = one_pass(*item)
            if rec is None:
                break
            record(rec)
    else:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            for fut in as_completed([pool.submit(one_pass, *item) for item in plan]):
                rec = fut.result()
                if rec is not None:
                    record(rec)

    payload = {
        "fingerprint": ablation_fingerprint(), "model": args.model, "arms": arms, "tasks": tasks,
        "repeat": args.repeat, "sync_lazy": bool(args.sync_lazy), "r4_branch": r4_branch,
        "provider": args.provider, "jobs": jobs, "sandbox_ro_paths": list(args.sandbox_ro_path), "ref_name": args.ref_name, "ref_fingerprint": ref_fingerprint,
        "package_fingerprint": package_fingerprint(REPO_ROOT),
        "planned_passes": planned, "crashes": crashes, "stopped_early": stopped_early, "runs": runs,
    }
    (out_dir / f"{stem}.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # Summary & Fisher p-value vs `tarantula`
    lines = [
        f"# Held-out ablation — {args.label}",
        f"- Fingerprint: `{payload['fingerprint']}` · model `{args.model}` · {args.repeat} repeat(s)",
        f"- Passes done: {len(runs)}/{planned} · crashes: {crashes} (a crashed pass counts as failed)"
        + (" · **series stopped early: too many crashes, do not read the table as a result**" if stopped_early else ""),
        f"- Index: {'without the model for every arm (--sync-lazy)' if args.sync_lazy else 'with the model for every arm'}"
        + (f" · reference `{args.ref_name}` frozen at start, package `{ref_fingerprint}` (checkout on `{r4_branch}`)" if r4_branch else ""),
        "",
        f"- Provider: `{args.provider}` · passes at the same time: {jobs}",
        "",
        "| Arm | Passes | Total | Crashes | Median tokens | Median model calls | Median wall (s) | Fisher p (vs tarantula) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    arms = [args.ref_name if a == "r4_ref" else a for a in arms]
    by_arm: dict[str, list[dict[str, Any]]] = {a: [] for a in arms}
    for r in runs:
        by_arm[r["arm"]].append(r)
    ref_entries = by_arm.get("tarantula") or []
    ref_pass = sum(1 for e in ref_entries if e["passed"])
    for arm in arms:
        ents = by_arm[arm]
        p_cnt = sum(1 for e in ents if e["passed"])
        ok_ents = [e for e in ents if not e.get("crashed")]
        med_tok = statistics.median(e["tokens"] for e in ok_ents) if ok_ents else 0.0
        n_crash = sum(1 for e in ents if e.get("crashed"))
        pval = fisher_exact_two_sided(ref_pass, len(ref_entries), p_cnt, len(ents)) if ref_entries and arm != "tarantula" else 1.0
        med_calls = statistics.median(e.get("llm_calls", 0) for e in ok_ents) if ok_ents else 0.0
        med_wall = statistics.median(e.get("wall", 0.0) for e in ok_ents) if ok_ents else 0.0
        lines.append(
            f"| `{arm}` | {p_cnt} | {len(ents)} | {n_crash} | {med_tok:.0f} | {med_calls:.0f} | {med_wall:.1f} | {pval:.4f} |"
        )
    md = "\n".join(lines) + "\n"
    (out_dir / f"{stem}.md").write_text(md, encoding="utf-8")
    if frozen_holder is not None:
        frozen_holder.cleanup()
    print("\n" + md)
    return 3 if stopped_early else 0  # 3: too many crashes, the table is not a result


if __name__ == "__main__":
    raise SystemExit(main())
