#!/usr/bin/env python3
"""Repeatable benchmark matrix: baseline / spider-harness / pi, same tasks, same local model.

Why a second runner next to `run_benchmark.py`:
- every mode is repeated N times and reported as k/N passes with medians (one run proves nothing);
- the harness total is given both WITH and WITHOUT its own indexing cost;
- the external `pi` harness is started with a closed stdin (it otherwise waits for EOF and silently
  times out), inside a `bwrap` sandbox when available, and a timeout is recorded as a timeout;
- results are written to a new timestamped file, never over a previous run.

The four original tasks are copied verbatim from `run_benchmark.py`. Task 5 was added by the author
of the fixes, before any run, to probe a file that does not fit in one tool reply; it is reported apart.

Everything is local (Ollama): no paid API is called.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks import run_benchmark as rb  # noqa: E402  (reuses the original helpers unchanged)
from benchmarks.bench_repo import FILES, create_benchmark_repo  # noqa: E402
from spider_harness.config import ProviderConfig  # noqa: E402
from spider_harness.llm import OllamaProvider  # noqa: E402

PI_TURN_TIMEOUT_S = 120  # same value as the original runner

# Which API the runs talk to. "ollama": the local server. "anthropic": the local gateway
# (benchmarks/claude_gateway.py), which holds the budget; `API_KEY_ENV` then names the variable that
# carries the gateway's own token (not a service credential).
PROVIDER_KIND = "ollama"
API_KEY_ENV = "SPIDER_GATEWAY_TOKEN"


# --------------------------------------------------------------------------- tasks
def _ledger_source() -> str:
    """~270-line module with exactly one wrong function in the middle (task 5 fixture)."""

    def tier(i: int) -> str:
        rate = 0.5 + i * 0.25
        floor = 0.10 + i * 0.05
        return (
            f"def fee_tier_{i}(amount: float) -> float:\n"
            f'    """Fee for tier {i}: {rate}% of the amount, never below {floor:.2f}."""\n'
            f"    fee = amount * {rate} / 100.0\n"
            f"    if fee < {floor:.2f}:\n"
            f"        return {floor:.2f}\n"
            f"    return round(fee, 2)\n"
        )

    wrong = (
        "def weighted_average(values: list[float], weights: list[float]) -> float:\n"
        '    """Return the weighted mean of `values` (0.0 when the weights sum to zero)."""\n'
        "    if len(values) != len(weights):\n"
        '        raise ValueError("values and weights must have the same length")\n'
        "    total_weight = sum(weights)\n"
        "    if total_weight == 0:\n"
        "        return 0.0\n"
        "    return sum(v * w for v, w in zip(values, weights)) / len(values)\n"
    )
    running = (
        "def running_total(amounts: list[float]) -> list[float]:\n"
        '    """Cumulative sums of `amounts`, rounded to cents."""\n'
        "    out: list[float] = []\n"
        "    acc = 0.0\n"
        "    for amount in amounts:\n"
        "        acc += amount\n"
        "        out.append(round(acc, 2))\n"
        "    return out\n"
    )
    blocks = ['"""Ledger reporting helpers."""\n', "from __future__ import annotations\n"]
    blocks += [tier(i) for i in range(1, 16)]
    blocks += [wrong, running]
    blocks += [tier(i) for i in range(16, 31)]
    return "\n\n".join(blocks)


_LEDGER_TEST = '''import unittest

from src.reports.ledger import fee_tier_3, running_total, weighted_average


class TestLedger(unittest.TestCase):
    def test_weighted_average_uses_the_weights(self):
        self.assertAlmostEqual(weighted_average([10.0, 20.0], [1.0, 3.0]), 17.5)

    def test_weighted_average_with_zero_weights(self):
        self.assertEqual(weighted_average([10.0, 20.0], [0.0, 0.0]), 0.0)

    def test_running_total(self):
        self.assertEqual(running_total([1.0, 2.5, 3.25]), [1.0, 3.5, 6.75])

    def test_fee_floor(self):
        self.assertEqual(fee_tier_3(1.0), 0.25)


if __name__ == "__main__":
    unittest.main()
'''


def _add_ledger_fixture(root: Path) -> None:
    (root / "src" / "reports").mkdir(parents=True, exist_ok=True)
    (root / "src" / "reports" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "reports" / "ledger.py").write_text(_ledger_source(), encoding="utf-8")
    (root / "tests" / "test_ledger.py").write_text(_LEDGER_TEST, encoding="utf-8")


# --------------------------------------------------------------------------- held-out tasks 6-8
# Written on 2026-12-01 before the first run of any harness version on them; never edited afterwards
# (`heldout_fingerprint()` is recorded in benchmarks/PROTOCOLE-R4.md).
_HELDOUT_FILES: dict[str, dict[str, str]] = {
    "task6_two_bugs_one_file": {
        "src/shipping/__init__.py": "",
        "src/shipping/rates.py": (
            '"""Shipping cost rules."""\n'
            "\n"
            'ZONE_FACTORS = {"local": 1.0, "national": 1.5, "international": 2.5}\n'
            "BASE_RATES = [  # (heaviest parcel in kg, price)\n"
            "    (1.0, 4.90),\n"
            "    (5.0, 8.50),\n"
            "    (20.0, 14.00),\n"
            "]\n"
            "OVERSIZE_RATE = 25.00\n"
            "\n"
            "\n"
            "def base_rate(weight_kg: float) -> float:\n"
            '    """Price of the lightest tier that can carry `weight_kg` (tier limits are inclusive)."""\n'
            "    for limit, price in BASE_RATES:\n"
            "        if weight_kg < limit:\n"
            "            return price\n"
            "    return OVERSIZE_RATE\n"
            "\n"
            "\n"
            "def shipping_cost(weight_kg: float, zone: str) -> float:\n"
            '    """Base rate multiplied by the zone factor, rounded to cents."""\n'
            "    if weight_kg <= 0:\n"
            '        raise ValueError("weight must be positive")\n'
            "    factor = ZONE_FACTORS[zone]\n"
            "    return round(base_rate(weight_kg) + factor, 2)\n"
        ),
        "tests/test_shipping.py": (
            "import unittest\n"
            "\n"
            "from src.shipping.rates import base_rate, shipping_cost\n"
            "\n"
            "\n"
            "class TestShipping(unittest.TestCase):\n"
            "    def test_tier_limit_is_inclusive(self):\n"
            "        self.assertEqual(base_rate(5.0), 8.50)\n"
            "\n"
            "    def test_zone_factor_multiplies(self):\n"
            '        self.assertEqual(shipping_cost(0.5, "national"), 7.35)\n'
            "\n"
            "    def test_local_parcel(self):\n"
            '        self.assertEqual(shipping_cost(2.0, "local"), 8.50)\n'
            "\n"
            "    def test_rejects_non_positive_weight(self):\n"
            "        with self.assertRaises(ValueError):\n"
            '            shipping_cost(0, "local")\n'
            "\n"
            "\n"
            'if __name__ == "__main__":\n'
            "    unittest.main()\n"
        ),
    },
    "task7_cause_in_other_file": {
        "src/scheduler/__init__.py": "",
        "src/scheduler/settings.py": (
            '"""Retry policy settings (single source of truth for the scheduler)."""\n'
            "\n"
            "BACKOFF_BASE_SECONDS = 2\n"
            "MAX_DELAY_SECONDS = 30\n"
            "MAX_ATTEMPTS = 8\n"
        ),
        "src/scheduler/retry.py": (
            '"""Exponential backoff helpers."""\n'
            "\n"
            "from src.scheduler.settings import BACKOFF_BASE_SECONDS, MAX_ATTEMPTS, MAX_DELAY_SECONDS\n"
            "\n"
            "\n"
            "def next_delay(attempt: int) -> int:\n"
            '    """Delay before retry number `attempt` (1-based): base * 2**(attempt-1), capped by the policy."""\n'
            "    if attempt < 1:\n"
            '        raise ValueError("attempt starts at 1")\n'
            "    return min(BACKOFF_BASE_SECONDS * 2 ** (attempt - 1), MAX_DELAY_SECONDS)\n"
            "\n"
            "\n"
            "def should_retry(attempt: int) -> bool:\n"
            '    """False once the policy\'s number of attempts is used up."""\n'
            "    return attempt < MAX_ATTEMPTS\n"
        ),
        "tests/test_retry.py": (
            "import unittest\n"
            "\n"
            "from src.scheduler import settings\n"
            "from src.scheduler.retry import next_delay, should_retry\n"
            "\n"
            "\n"
            "class TestRetry(unittest.TestCase):\n"
            "    def test_first_delays_double(self):\n"
            "        self.assertEqual([next_delay(n) for n in (1, 2, 3)], [2, 4, 8])\n"
            "\n"
            "    def test_delay_is_capped_at_one_minute(self):\n"
            "        self.assertEqual(next_delay(7), 60)\n"
            "\n"
            "    def test_cap_is_the_policy_setting(self):\n"
            "        self.assertEqual(next_delay(20), settings.MAX_DELAY_SECONDS)\n"
            "\n"
            "    def test_gives_up_after_max_attempts(self):\n"
            "        self.assertFalse(should_retry(8))\n"
            "\n"
            "\n"
            'if __name__ == "__main__":\n'
            "    unittest.main()\n"
        ),
    },
    "task8_report_only": {
        "src/quota/__init__.py": "",
        "src/quota/usage.py": (
            '"""Monthly usage quota."""\n'
            "\n"
            "from datetime import date\n"
            "\n"
            "\n"
            "def remaining(limit: int, used: int) -> int:\n"
            '    """Units left this month, never negative."""\n'
            "    return max(0, limit - used)\n"
            "\n"
            "\n"
            "def needs_reset(last_reset: date, today: date) -> bool:\n"
            '    """True when `today` is in a later calendar month than `last_reset`."""\n'
            "    return today.month != last_reset.month\n"
        ),
        "tests/test_quota.py": (
            "import unittest\n"
            "from datetime import date\n"
            "\n"
            "from src.quota.usage import needs_reset, remaining\n"
            "\n"
            "\n"
            "class TestQuota(unittest.TestCase):\n"
            "    def test_remaining_never_negative(self):\n"
            "        self.assertEqual(remaining(100, 130), 0)\n"
            "\n"
            "    def test_reset_when_month_changes(self):\n"
            "        self.assertTrue(needs_reset(date(2026, 3, 31), date(2026, 4, 1)))\n"
            "\n"
            "    def test_reset_after_exactly_one_year(self):\n"
            "        self.assertTrue(needs_reset(date(2025, 4, 10), date(2026, 4, 10)))\n"
            "\n"
            "\n"
            'if __name__ == "__main__":\n'
            "    unittest.main()\n"
        ),
    },
}

_HELDOUT_TURNS: dict[str, list[str]] = {
    "task6_two_bugs_one_file": [
        "`python3 -m unittest tests/test_shipping.py` fails. Fix `src/shipping/rates.py` and re-run the test "
        "until it passes."
    ],
    "task7_cause_in_other_file": [
        "Retries must wait at most 60 seconds. `python3 -m unittest tests/test_retry.py` fails: fix the code "
        "(not the test) and re-run it."
    ],
    "task8_report_only": [
        "Run `python3 -m unittest tests/test_quota.py` and tell me which test fails and why. "
        "Do not edit any file."
    ],
}


def heldout_fingerprint() -> str:
    """SHA-256 of the held-out tasks (files and prompts): proves they did not change after the first run."""
    blob = json.dumps({"files": _HELDOUT_FILES, "turns": _HELDOUT_TURNS}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _heldout_prepare(task_id: str) -> Callable[[Path], None]:
    def prepare(root: Path) -> None:
        for rel, content in _HELDOUT_FILES[task_id].items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    return prepare


def _pristine_test_passes(root: Path, task_id: str, test_rel: str) -> bool:
    """Run the oracle on the test file as shipped: a run that edits the test to make it pass still fails."""
    (root / test_rel).write_text(_HELDOUT_FILES[task_id][test_rel], encoding="utf-8")
    return rb._run_unittest(root, test_rel)


def _sources_untouched(root: Path, task_id: str) -> bool:
    """True when every Python file under src/ and tests/ still has its shipped content."""
    expected = {**FILES, **_HELDOUT_FILES[task_id]}
    for sub in ("src", "tests"):
        for fp in sorted((root / sub).rglob("*.py")):
            rel = fp.relative_to(root).as_posix()
            if expected.get(rel) != fp.read_text(encoding="utf-8"):
                return False
    return all((root / rel).is_file() for rel in expected if rel.endswith(".py"))


def build_tasks() -> list[dict[str, Any]]:
    """Tasks 1-4: verbatim copies of `run_benchmark.run_all_benchmarks`. Task 5: added, reported apart."""
    return [
        {
            "id": "task1_multifile_bugfix",
            "origin": "original",
            "turns": [
                "Fix the JWT clock-skew configuration bug so tokens with 3s skew are accepted, "
                "and verify by running `python3 -m unittest tests/test_auth.py`."
            ],
            "compact_every": 6,
            "verify": lambda r, _rep: rb._run_unittest(r, "tests/test_auth.py"),
        },
        {
            "id": "task2_thematic_learning",
            "origin": "original",
            "turns": [
                "Run `python3 -m unittest tests/test_billing_tax.py`, fix `src/billing/tax.py` using `Decimal` with `ROUND_HALF_UP`, and re-run the test.",
                "Now fix `src/billing/invoice.py` so `python3 -m unittest tests/test_billing_invoice.py` passes.",
            ],
            "compact_every": 6,
            "verify": lambda r, _rep: rb._run_unittest(r, "tests/test_billing_tax.py")
            and rb._run_unittest(r, "tests/test_billing_invoice.py"),
        },
        {
            "id": "task3_mcp_discovery",
            "origin": "original",
            "turns": [
                "Read `src/inventory/policy.py`, use the MCP tool `compute_reorder_point` with "
                "daily_demand=12, lead_time_days=5, safety_stock=15, update `REORDER_POINT` in `src/inventory/policy.py`, "
                "and run `python3 -m unittest tests/test_inventory.py`."
            ],
            "compact_every": 6,
            "verify": lambda r, _rep: rb._run_unittest(r, "tests/test_inventory.py"),
        },
        {
            "id": "task4_multiturn_compaction",
            "origin": "original",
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
        {
            "id": "task5_large_file_bugfix",
            "origin": "added",
            "turns": [
                "The test `python3 -m unittest tests/test_ledger.py` fails. Find and fix the bug in "
                "`src/reports/ledger.py`, then re-run the test."
            ],
            "compact_every": 6,
            "prepare": _add_ledger_fixture,
            "verify": lambda r, _rep: rb._run_unittest(r, "tests/test_ledger.py"),
        },
        {
            "id": "task6_two_bugs_one_file",
            "origin": "held-out",
            "turns": _HELDOUT_TURNS["task6_two_bugs_one_file"],
            "compact_every": 6,
            "prepare": _heldout_prepare("task6_two_bugs_one_file"),
            "verify": lambda r, _rep: _pristine_test_passes(r, "task6_two_bugs_one_file", "tests/test_shipping.py"),
        },
        {
            "id": "task7_cause_in_other_file",
            "origin": "held-out",
            "turns": _HELDOUT_TURNS["task7_cause_in_other_file"],
            "compact_every": 6,
            "prepare": _heldout_prepare("task7_cause_in_other_file"),
            "verify": lambda r, _rep: _pristine_test_passes(r, "task7_cause_in_other_file", "tests/test_retry.py"),
        },
        {
            "id": "task8_report_only",
            "origin": "held-out",
            "turns": _HELDOUT_TURNS["task8_report_only"],
            "compact_every": 6,
            "prepare": _heldout_prepare("task8_report_only"),
            "verify": lambda r, rep: bool(rep)
            and "test_reset_after_exactly_one_year" in rep[-1]
            and _sources_untouched(r, "task8_report_only"),
        },
    ]


# --------------------------------------------------------------------------- pi: no-think proxy + sandbox
class _NoThinkProxy(BaseHTTPRequestHandler):
    """Forward to Ollama and force `reasoning_effort: "none"` on chat completions.

    With this model Ollama's OpenAI-compatible endpoint thinks by default, and `pi --thinking off`
    sends no parameter at all, so "off" has no effect without this.
    """

    upstream = "http://localhost:11434"

    def _relay(self, body: bytes | None) -> None:
        headers = {k: v for k in ("Content-Type", "Authorization", "Accept") if (v := self.headers.get(k))}
        req = urllib.request.Request(self.upstream + self.path, data=body, method=self.command, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                self.send_response(resp.status)
                self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
                self.send_header("Connection", "close")
                self.end_headers()
                while True:
                    chunk = resp.read1(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            self.send_response(exc.code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        except (OSError, urllib.error.URLError):
            self.send_response(502)
            self.send_header("Connection", "close")
            self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.endswith("/chat/completions"):
            try:
                payload = json.loads(body)
                payload["reasoning_effort"] = "none"
                body = json.dumps(payload).encode("utf-8")
            except json.JSONDecodeError:
                pass
        self._relay(body)

    def do_GET(self) -> None:  # noqa: N802
        self._relay(None)

    def log_message(self, fmt: str, *args: Any) -> None:
        return


def start_no_think_proxy(upstream: str) -> tuple[ThreadingHTTPServer, str]:
    handler = type("Handler", (_NoThinkProxy,), {"upstream": upstream.rstrip("/")})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _pi_models_json(base_url: str, model: str) -> str:
    if PROVIDER_KIND == "anthropic":
        return json.dumps(
            {
                "providers": {
                    "gateway": {
                        "baseUrl": base_url.rstrip("/"),
                        "api": "anthropic-messages",
                        "apiKey": os.environ.get(API_KEY_ENV, ""),
                        "models": [{"id": model, "name": model, "reasoning": False, "contextWindow": 200000, "maxTokens": 4096}],
                    }
                }
            }
        )
    return json.dumps(
        {
            "providers": {
                "ollama": {
                    "baseUrl": base_url.rstrip("/") + "/v1",
                    "api": "openai-completions",
                    "apiKey": "ollama",
                    "compat": {"supportsDeveloperRole": False},
                    "models": [{"id": model, "name": model, "reasoning": False, "contextWindow": 32768, "maxTokens": 8192}],
                }
            }
        }
    )


def _pi_invocation(work: Path, repo: Path, agent_dir: Path) -> tuple[list[str], dict[str, str], bool]:
    """Command prefix that starts pi: sandboxed (home hidden) when bwrap is available."""
    pi_exe = shutil.which("pi")
    node_exe = shutil.which("node")
    if not pi_exe or not node_exe:
        raise FileNotFoundError("`pi` and `node` must be on PATH for the pi mode.")
    pi_js = Path(pi_exe).resolve()
    node = Path(node_exe).resolve()
    home = str(Path.home())
    env = {
        "PATH": f"{node.parent}:/usr/local/bin:/usr/bin:/bin",
        "HOME": home,
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "TERM": "dumb",
        "PI_CODING_AGENT_DIR": str(agent_dir),
    }
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return [str(node), str(pi_js)], env, False
    node_prefix = node.parent.parent
    npm_prefix = pi_js.parents[5] if len(pi_js.parents) > 5 else pi_js.parent
    cmd = [
        bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
        "--tmpfs", "/tmp", "--tmpfs", home,
        "--ro-bind", str(node_prefix), str(node_prefix),
        "--ro-bind", str(npm_prefix), str(npm_prefix),
        "--bind", str(work), str(work),
        "--chdir", str(repo), "--unshare-pid", "--die-with-parent",
        str(node), str(pi_js),
    ]
    return cmd, env, True


def _count_thinking_blocks(raw_stdout: str) -> int:
    count = 0
    for line in (raw_stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        msg = ev.get("message") if ev.get("type") == "message_end" else None
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            count += sum(
                1
                for blk in msg.get("content") or []
                if isinstance(blk, dict) and blk.get("type") == "thinking" and str(blk.get("thinking") or "").strip()
            )
    return count


def run_pi(repo: Path, work: Path, model: str, llm_base_url: str, turns: list[str], thinking: str) -> tuple[list[str], dict[str, Any]]:
    agent_dir = work / "pi-agent"
    sess_dir = work / "pi-sessions"
    agent_dir.mkdir(parents=True, exist_ok=True)
    sess_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "models.json").write_text(_pi_models_json(llm_base_url, model), encoding="utf-8")
    prefix, env, sandboxed = _pi_invocation(work, repo, agent_dir)

    replies: list[str] = []
    m: dict[str, Any] = {"tokens_in": 0, "tokens_out": 0, "peak": 0, "llm_calls": 0, "timeouts": 0,
                         "thinking_blocks": 0, "sandboxed": sandboxed, "setup_tokens": 0}
    t0 = time.perf_counter()
    for idx, prompt in enumerate(turns):
        cmd = prefix + [
            "--offline", "--no-extensions", "--no-skills", "--no-prompt-templates", "--no-themes", "--no-context-files",
            "--provider", "gateway" if PROVIDER_KIND == "anthropic" else "ollama",
            "--model", model, "--thinking", thinking, "--mode", "json", "--session-dir", str(sess_dir),
        ]
        if idx > 0:
            existing = sorted(sess_dir.rglob("*.jsonl"))
            cmd += ["--session", str(existing[-1])] if existing else ["-c"]
        cmd += ["-p", prompt]
        try:
            proc = subprocess.run(
                cmd, cwd=str(repo), env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=PI_TURN_TIMEOUT_S, check=False,
            )
            raw = proc.stdout or ""
        except subprocess.TimeoutExpired as exc:
            m["timeouts"] += 1
            partial = exc.stdout
            raw = partial.decode("utf-8", errors="replace") if isinstance(partial, bytes) else (partial or "")
        reply, tin, tout, peak, calls = rb._parse_pi_json_output(raw)
        replies.append(reply)
        m["tokens_in"] += tin
        m["tokens_out"] += tout
        m["peak"] = max(m["peak"], peak)
        m["llm_calls"] += calls
        m["thinking_blocks"] += _count_thinking_blocks(raw)
    m["wall"] = time.perf_counter() - t0
    return replies, m


# --------------------------------------------------------------------------- baseline / harness
def _provider(model: str, base_url: str) -> Any:
    if PROVIDER_KIND == "anthropic":
        from spider_harness.llm import AnthropicProvider  # noqa: PLC0415  (every version of the package has it)

        # Only fields that exist in every version of ProviderConfig, the original included.
        cfg = ProviderConfig(kind="anthropic", model=model, base_url=base_url.rstrip("/") + "/v1", api_key_env=API_KEY_ENV)
        return rb.CountingProvider(AnthropicProvider(cfg))
    return rb.CountingProvider(OllamaProvider(ProviderConfig(kind="ollama", model=model, base_url=base_url, think=False)))


def run_baseline(repo: Path, model: str, base_url: str, turns: list[str], max_steps: int) -> tuple[list[str], dict[str, Any]]:
    prov = _provider(model, base_url)
    replies, wall = rb._run_baseline_turns(repo, prov, turns, max_steps=max_steps)
    return replies, {"tokens_in": prov.tokens_in, "tokens_out": prov.tokens_out, "peak": prov.peak_prompt_tokens,
                     "llm_calls": prov.calls_count, "wall": wall, "setup_tokens": 0}


def run_harness(
    repo: Path,
    model: str,
    base_url: str,
    turns: list[str],
    max_steps: int,
    compact_every: int,
    ai_index_batch_size: int = 1,
    lazy_ai_index: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    prov = _provider(model, base_url)
    trace: list[str] = []
    meta: dict[str, Any] = {}
    replies, wall, setup_tokens, dups, learned = rb._run_harness_turns(
        repo,
        prov,
        turns,
        max_steps=max_steps,
        compact_every=compact_every,
        ai_index_batch_size=ai_index_batch_size,
        lazy_ai_index=lazy_ai_index,
        out_trace=trace,
        out_meta=meta,
    )
    return replies, {
        "tokens_in": prov.tokens_in,
        "tokens_out": prov.tokens_out,
        "peak": prov.peak_prompt_tokens,
        "llm_calls": prov.calls_count,
        "wall": wall,
        "setup_tokens": setup_tokens,
        "duplicates_blocked": dups,
        "learned_errors": list(learned),
        "tool_trace": trace,
        "scaffold_tier": meta.get("scaffold_tier", ""),
        "prey_nodes_max": int(meta.get("prey_nodes_max", 0)),
    }


# --------------------------------------------------------------------------- matrix
def run_matrix(args: argparse.Namespace) -> dict[str, Any]:
    tasks = [t for t in build_tasks() if args.tasks == "all" or t["id"].split("_")[0] in {f"task{n}" for n in args.tasks.split(",")}]
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    proxy_server = None
    pi_llm_url = args.base_url
    if "pi" in modes and args.pi_thinking == "off" and PROVIDER_KIND == "ollama":
        proxy_server, pi_llm_url = start_no_think_proxy(args.base_url)  # the gateway does this for Claude

    runs: list[dict[str, Any]] = []
    try:
        for rep in range(1, args.repeat + 1):
            for task in tasks:
                for mode in modes:
                    with tempfile.TemporaryDirectory(prefix="spider-bench-") as tmp:
                        work = Path(tmp)
                        repo = work / "repo"
                        repo.mkdir()
                        create_benchmark_repo(repo)
                        if "prepare" in task:
                            task["prepare"](repo)
                        entry: dict[str, Any] = {"repeat": rep, "task": task["id"], "origin": task["origin"], "mode": mode}
                        try:
                            if mode == "baseline":
                                replies, metrics = run_baseline(repo, args.model, args.base_url, task["turns"], args.max_steps)
                            elif mode == "harness":
                                replies, metrics = run_harness(
                                    repo,
                                    args.model,
                                    args.base_url,
                                    task["turns"],
                                    args.max_steps,
                                    task["compact_every"],
                                    ai_index_batch_size=getattr(args, "sync_batch", 1),
                                    lazy_ai_index=getattr(args, "sync_lazy", False),
                                )
                            elif mode == "pi":
                                replies, metrics = run_pi(repo, work, args.model, pi_llm_url, task["turns"], "off")
                            else:
                                raise ValueError(f"unknown mode {mode!r}")
                            entry.update(metrics)
                            entry["passed"] = bool(task["verify"](repo, replies))
                        except Exception as exc:  # noqa: BLE001 - a crashed run is a failed run, recorded as such
                            entry.update({"passed": False, "error": f"{type(exc).__name__}: {exc}"[:300]})
                        entry["total_tokens"] = int(entry.get("tokens_in", 0)) + int(entry.get("tokens_out", 0))
                        entry["total_tokens_with_setup"] = entry["total_tokens"] + int(entry.get("setup_tokens", 0))
                        entry["wall"] = round(float(entry.get("wall", 0.0)), 2)
                        runs.append(entry)
                        print(
                            f"[{rep}/{args.repeat}] {task['id']:28} {mode:9} "
                            f"{'PASS' if entry['passed'] else 'FAIL'} tokens={entry['total_tokens']:6d} "
                            f"(+setup {entry.get('setup_tokens', 0)}) calls={entry.get('llm_calls', 0):3d} "
                            f"wall={entry['wall']:6.1f}s"
                            + (f" timeouts={entry['timeouts']}" if entry.get("timeouts") else "")
                            + (f" thinking_blocks={entry['thinking_blocks']}" if entry.get("thinking_blocks") else "")
                            + (f" trace={entry['tool_trace']}" if getattr(args, "trace", False) and entry.get("tool_trace") else "")
                            + (f" ERROR {entry['error']}" if entry.get("error") else ""),
                            flush=True,
                        )
    finally:
        if proxy_server is not None:
            proxy_server.shutdown()

    return {
        "meta": {
            "label": args.label,
            "started": args.started,
            "model": args.model,
            "provider": PROVIDER_KIND,
            "base_url": args.base_url,
            "repeat": args.repeat,
            "modes": modes,
            "max_steps": args.max_steps,
            "pi_thinking": args.pi_thinking,
            "pi_turn_timeout_s": PI_TURN_TIMEOUT_S,
            "spider_package": str(REPO_ROOT.name),
        },
        "runs": runs,
        "aggregate": aggregate(runs),
    }


def aggregate(runs: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for entry in runs:
        cell = out.setdefault(entry["task"], {}).setdefault(entry["mode"], [])
        cell.append(entry)
    summary: dict[str, Any] = {}
    for task, by_mode in out.items():
        summary[task] = {}
        for mode, entries in by_mode.items():
            med: Callable[[str], float] = lambda key, e=entries: statistics.median(float(x.get(key, 0)) for x in e)  # noqa: E731
            summary[task][mode] = {
                "passes": sum(1 for e in entries if e["passed"]),
                "n": len(entries),
                "median_tokens": med("total_tokens"),
                "median_tokens_with_setup": med("total_tokens_with_setup"),
                "min_tokens": min(e["total_tokens"] for e in entries),
                "max_tokens": max(e["total_tokens"] for e in entries),
                "median_llm_calls": med("llm_calls"),
                "median_wall": med("wall"),
                "timeouts": sum(int(e.get("timeouts", 0)) for e in entries),
                "errors": sum(1 for e in entries if e.get("error")),
                "thinking_blocks": sum(int(e.get("thinking_blocks", 0)) for e in entries),
            }
    return summary


def render_report(data: dict[str, Any]) -> str:
    meta = data["meta"]
    lines = [
        f"# Benchmark matrix — {meta['label']}",
        "",
        f"- Started: {meta['started']} · model `{meta['model']}` · {meta['repeat']} repeat(s) per cell · max_steps {meta['max_steps']}",
        f"- Spider package under test: `{meta['spider_package']}` · pi thinking: `{meta['pi_thinking']}` · pi turn timeout {meta['pi_turn_timeout_s']} s",
        "- Cells show `passes/N · median tokens (min–max) · median LLM calls · median wall time`.",
        "- For the harness, `+idx` is the median total including its own indexing calls.",
        "",
        "| Task | Mode | Passes | Tokens (median, min–max) | LLM calls | Wall |",
        "|---|---|---|---|---|---|",
    ]
    for task, by_mode in data["aggregate"].items():
        for mode, c in by_mode.items():
            tokens = f"{c['median_tokens']:.0f} ({c['min_tokens']}–{c['max_tokens']})"
            if mode == "harness":
                tokens += f" · +idx {c['median_tokens_with_setup']:.0f}"
            flags = "".join(
                [f" · {c['timeouts']} timeout(s)" if c["timeouts"] else "", f" · {c['errors']} crash(es)" if c["errors"] else "",
                 f" · {c['thinking_blocks']} thinking block(s)" if c["thinking_blocks"] else ""]
            )
            lines.append(f"| `{task}` | {mode} | {c['passes']}/{c['n']}{flags} | {tokens} | {c['median_llm_calls']:.0f} | {c['median_wall']:.1f}s |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    global PROVIDER_KIND, API_KEY_ENV  # noqa: PLW0603
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="qwen3:8b")
    parser.add_argument("--base-url", default="http://localhost:11434")
    parser.add_argument("--max-steps", type=int, default=10)
    parser.add_argument("--modes", default="baseline,harness,pi", help="comma list among baseline,harness,pi")
    parser.add_argument("--tasks", default="all", help="`all` or a comma list of task numbers, e.g. 1,3,5")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--label", default="run")
    parser.add_argument("--pi-thinking", choices=["off", "as-invoked"], default="off",
                        help="off = thinking really disabled through a local proxy; as-invoked = what `pi --thinking off` does")
    parser.add_argument("--out-dir", required=True, help="directory for the timestamped JSON + Markdown (never overwritten)")
    parser.add_argument("--provider", choices=["ollama", "anthropic"], default="ollama",
                        help="anthropic = through benchmarks/claude_gateway.py; --base-url is then http://127.0.0.1:PORT/r/LABEL")
    parser.add_argument("--api-key-env", default=API_KEY_ENV, help="variable holding the gateway token (anthropic only)")
    parser.add_argument("--trace", action="store_true", help="Print compact tool_trace per harness run")
    parser.add_argument("--sync-batch", type=int, default=1, help="Batch size for initial harness AI indexing")
    parser.add_argument("--sync-lazy", action="store_true", help="Use lazy AI indexing for initial harness sync")
    args = parser.parse_args(argv)
    args.started = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    PROVIDER_KIND, API_KEY_ENV = args.provider, args.api_key_env

    data = run_matrix(args)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{_dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{args.label}"
    (out_dir / f"{stem}.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    report = render_report(data)
    (out_dir / f"{stem}.md").write_text(report, encoding="utf-8")
    print("\n" + report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
