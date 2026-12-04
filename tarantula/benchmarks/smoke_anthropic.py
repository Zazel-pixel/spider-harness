#!/usr/bin/env python3
"""One real agent turn with the Anthropic provider exactly as it is written (a few tenths of a cent).

Two ways to reach the API:

    --gateway   through benchmarks/claude_gateway.py in strict mode (body forwarded untouched) and the
                `ant` command. Checks the request body and the reading of the reply. The HTTP headers
                of the provider (`x-api-key`, `anthropic-version`) are NOT exercised on this path.
    --direct    straight to https://api.anthropic.com with the key found in ANTHROPIC_API_KEY. Checks
                the headers too. Meant to be run by a person:  skm run anthropic -- python3 benchmarks/smoke_anthropic.py --direct

The task: one wrong operator in a ten-line module, with its test. Bounds: 6 steps, 1024 output tokens
per reply, and with --gateway a spending cap (default 0.05 USD).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from benchmarks.claude_gateway import Gateway, GatewayConfig, summarize_ledger  # noqa: E402
from spider_harness.agent import SpiderAgent  # noqa: E402
from spider_harness.config import ProviderConfig, SpiderPaths, default_config, ensure_spider_dirs  # noqa: E402
from spider_harness.db import SpiderDB  # noqa: E402
from spider_harness.llm import AnthropicProvider, LLMResponse  # noqa: E402

FILES = {
    "calc.py": "def add(a, b):\n    return a - b\n",
    "test_calc.py": "import unittest\n\nfrom calc import add\n\n\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
}


class Recording(AnthropicProvider):
    """The provider itself, plus a note of what each reply cost in tokens."""

    def __init__(self, config: ProviderConfig) -> None:
        super().__init__(config)
        self.replies: list[dict[str, int | str]] = []

    def chat(self, messages, tools=None, json_mode=False, temperature=0.1) -> LLMResponse:  # type: ignore[no-untyped-def]
        resp = super().chat(messages, tools=tools, json_mode=json_mode, temperature=temperature)
        self.replies.append({"prompt": resp.tokens_in, "cache_read": resp.cache_read_tokens,
                             "cache_write": resp.cache_write_tokens, "output": resp.tokens_out,
                             "stop": str(resp.raw.get("stop_reason")), "tools": ",".join(c.name for c in resp.tool_calls)})
        return resp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--gateway", action="store_true")
    mode.add_argument("--direct", action="store_true")
    parser.add_argument("--model", default="claude-haiku-5-5")
    parser.add_argument("--ledger", type=Path, help="gateway ledger to append to (default: a temporary file)")
    parser.add_argument("--cap-usd", type=float, default=0.05)
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="spider-smoke-") as tmp, tempfile.TemporaryDirectory() as home:
        os.environ["SPIDER_HOME"] = home
        root = Path(tmp) / "project"
        root.mkdir()
        for rel, text in FILES.items():
            (root / rel).write_text(text, encoding="utf-8")
        gateway = None
        if args.gateway:
            ledger = args.ledger or Path(tmp) / "ledger.jsonl"
            gateway = Gateway(GatewayConfig(cap_usd=args.cap_usd, ledger_path=ledger, normalize=False))
            base_url = gateway.start() + "/r/smoke/v1"
            os.environ["SPIDER_SMOKE_TOKEN"] = gateway.token
            key_env = "SPIDER_SMOKE_TOKEN"
        else:
            base_url, key_env = "https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"
            if not os.environ.get(key_env):
                print("ANTHROPIC_API_KEY is not set. Run:  skm run anthropic -- python3 benchmarks/smoke_anthropic.py --direct")
                return 2
        provider = Recording(ProviderConfig(kind="anthropic", model=args.model, base_url=base_url, api_key_env=key_env,
                                            max_output_tokens=1024))
        paths = SpiderPaths.from_root(root)
        ensure_spider_dirs(paths)
        config = default_config()
        config.web.enabled = False
        config.skills.enabled = False
        try:
            with SpiderDB(paths.db_file) as db:
                agent = SpiderAgent(paths, db, config, provider, auto_sync_before_turn=False)
                result = agent.run_turn("Fix `add` in calc.py and run `python3 -m unittest test_calc.py`.", max_steps=6)
        finally:
            if gateway is not None:
                gateway.stop()
        check = subprocess.run([sys.executable, "-m", "unittest", "test_calc.py"], cwd=root, capture_output=True, text=True)
        report = {
            "path": "gateway (strict)" if args.gateway else "direct",
            "model": args.model,
            "test_passes_after_the_turn": check.returncode == 0,
            "turn_verified": result.verified,
            "model_calls": len(provider.replies),
            "replies": provider.replies,
            "no_thinking_form": provider._no_thinking_form,
        }
        if gateway is not None:
            report["ledger"] = summarize_ledger(gateway.config.ledger_path)
        print(json.dumps(report, indent=2))
        return 0 if check.returncode == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
