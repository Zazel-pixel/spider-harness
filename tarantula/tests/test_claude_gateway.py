"""Tests of benchmarks/claude_gateway.py. Offline: the `ant` command is replaced by a local script."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from benchmarks.claude_gateway import Gateway, GatewayConfig, normalize_request, summarize_ledger, usage_cost
from spider_harness.config import ProviderConfig
from spider_harness.llm import _RETRY_STATUSES, AnthropicProvider

FAKE_ANT = r'''#!/usr/bin/env python3
import json, os, sys
body = json.load(sys.stdin)
with open(os.environ["FAKE_ANT_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:3], "body": body}) + "\n")
if sys.argv[1:3] == ["messages", "count-tokens"]:
    print(json.dumps({"input_tokens": 123}))
    sys.exit(0)
if "temperature" in body:
    print(json.dumps({"type": "error", "error": {"type": "invalid_request_error",
                      "message": "temperature: Extra inputs are not permitted"}, "request_id": "req_1"}))
    sys.stderr.write('POST "https://api.anthropic.com/v1/messages": 400 Bad Request\n')
    sys.exit(1)
print(json.dumps({"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
    "content": [{"type": "text", "text": "hello"},
                {"type": "tool_use", "id": "toolu_1", "name": "fs", "input": {"action": "read"}}],
    "stop_reason": "tool_use", "stop_sequence": None,
    "usage": {"input_tokens": 1000, "cache_creation_input_tokens": 2000,
              "cache_read_input_tokens": 3000, "output_tokens": 100}}))
'''

REQUEST = {
    "model": "claude-haiku-5-5", "max_tokens": 16000, "temperature": 0.1,
    "system": "You are a coding agent.",
    "tools": [{"name": "fs", "description": "files", "eager_input_streaming": True,
               "input_schema": {"type": "object", "properties": {"action": {"type": "string", "enum": ["read", "edit"]}},
                                "required": ["action"]}}],
    "messages": [{"role": "user", "content": [{"type": "text", "text": "fix it", "cache_control": {"type": "ephemeral", "ttl": "1h"}}]}],
}


class GatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.ant = self.dir / "ant"
        self.ant.write_text(FAKE_ANT, encoding="utf-8")
        self.ant.chmod(self.ant.stat().st_mode | stat.S_IXUSR)
        self.log = self.dir / "ant.log"
        self.ledger = self.dir / "ledger.jsonl"
        patcher = mock.patch.dict(os.environ, {"FAKE_ANT_LOG": str(self.log)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)

    def gateway(self, **overrides: object) -> tuple[Gateway, str]:
        config = GatewayConfig(ledger_path=self.ledger, ant_bin=str(self.ant), cap_usd=1.0)
        for key, value in overrides.items():
            setattr(config, key, value)
        gateway = Gateway(config)
        url = gateway.start()
        self.addCleanup(gateway.stop)
        return gateway, url

    def post(self, url: str, token: str, body: dict, label: str = "runA") -> tuple[int, dict | bytes, str]:
        req = urllib.request.Request(
            f"{url}/r/{label}/v1/messages", data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-api-key": token}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw, ctype, status = resp.read(), resp.headers.get("Content-Type", ""), resp.status
        except urllib.error.HTTPError as exc:
            raw, ctype, status = exc.read(), exc.headers.get("Content-Type", ""), exc.code
            exc.close()
        return status, (json.loads(raw) if "json" in ctype else raw), ctype

    def forwarded(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def entries(self) -> list[dict]:
        return [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]

    # ------------------------------------------------------------------ cost
    def test_cost_counts_the_four_usage_fields_and_the_long_prompt_rate(self) -> None:
        cost, no_cache, prompt = usage_cost("claude-haiku-5-5", {
            "input_tokens": 1000, "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 3000, "output_tokens": 100})
        self.assertAlmostEqual(cost, 0.00043, places=8)
        self.assertAlmostEqual(no_cache, 0.00065, places=8)
        self.assertEqual(prompt, 6000)
        long_cost, _, _ = usage_cost("claude-haiku-5-5", {"input_tokens": 150_000, "output_tokens": 1000})
        self.assertAlmostEqual(long_cost, 0.0775, places=6)
        hour, _, _ = usage_cost("claude-haiku-5-5", {"cache_creation_input_tokens": 1000,
                                                    "cache_creation": {"ephemeral_1h_input_tokens": 1000}})
        self.assertAlmostEqual(hour, 0.0002, places=8)

    # ------------------------------------------------------------------ the common rules
    def test_a_request_is_normalised_forwarded_and_written_to_the_ledger(self) -> None:
        gateway, url = self.gateway()
        status, reply, _ = self.post(url, gateway.token, REQUEST)
        self.assertEqual(status, 200)
        self.assertEqual(reply["content"][0]["text"], "hello")
        sent = self.forwarded()[0]["body"]
        self.assertNotIn("temperature", sent)
        self.assertEqual(sent["thinking"], {"type": "disabled"})
        self.assertEqual(sent["max_tokens"], 4096)
        self.assertEqual(sent["system"], [{"type": "text", "text": "You are a coding agent.", "cache_control": {"type": "ephemeral"}}])
        self.assertEqual(sent["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("cache_control", sent["messages"][0]["content"][0])  # the client's own marker is gone
        self.assertNotIn("eager_input_streaming", sent["tools"][0])
        entry = self.entries()[0]
        self.assertEqual((entry["label"], entry["seq"], entry["status"]), ("runA", 1, "ok"))
        self.assertAlmostEqual(entry["cost_usd"], 0.00043, places=8)
        self.assertEqual(entry["prompt_tokens"], 6000)
        self.assertIn("removed:temperature", entry["changes"])
        self.assertAlmostEqual(gateway.spent_usd, 0.00043, places=8)
        self.assertEqual(REQUEST["temperature"], 0.1)  # the caller's object is not modified

    def test_strict_mode_forwards_the_body_as_it_is_and_an_error_costs_nothing(self) -> None:
        gateway, url = self.gateway(normalize=False)
        status, reply, _ = self.post(url, gateway.token, REQUEST)
        self.assertEqual(status, 400)
        self.assertIn("temperature", reply["error"]["message"])
        self.assertEqual(self.forwarded()[0]["body"]["temperature"], 0.1)
        entry = self.entries()[0]
        self.assertEqual((entry["status"], entry["cost_usd"]), ("upstream_error", 0.0))
        self.assertEqual(gateway.spent_usd, 0.0)

    # ------------------------------------------------------------------ the cap
    def test_the_cap_refuses_before_calling_upstream(self) -> None:
        gateway, url = self.gateway(cap_usd=0.003)
        statuses = [self.post(url, gateway.token, REQUEST)[0] for _ in range(6)]
        self.assertEqual(statuses[0], 200)
        self.assertEqual(statuses[-1], 402)
        self.assertEqual(statuses, sorted(statuses))  # once refused, always refused
        self.assertEqual(len(self.forwarded()), statuses.count(200))
        self.assertTrue(gateway.cap_reached)
        self.assertLessEqual(gateway.spent_usd, 0.003)
        self.assertEqual(self.entries()[-1]["status"], "refused_cap")
        self.assertNotIn(402, _RETRY_STATUSES)  # the harness must not hammer a refusal

    def test_the_total_is_the_ledger_not_the_process(self) -> None:
        first, url = self.gateway()
        self.post(url, first.token, REQUEST)
        self.post(url, first.token, REQUEST)
        first.stop()
        second = Gateway(GatewayConfig(ledger_path=self.ledger, ant_bin=str(self.ant)))
        second.load_ledger()
        self.assertAlmostEqual(second.spent_usd, 0.00086, places=8)
        totals = summarize_ledger(self.ledger)
        self.assertEqual((totals["requests"], totals["ok"], totals["prompt_tokens"]), (2, 2, 12000))

    def test_only_the_allowed_model_and_the_right_token_pass(self) -> None:
        gateway, url = self.gateway()
        status, reply, _ = self.post(url, gateway.token, {**REQUEST, "model": "claude-opus-5-5"})
        self.assertEqual(status, 400)
        self.assertIn("not allowed", reply["error"]["message"])
        status, _, _ = self.post(url, "wrong-token", REQUEST)
        self.assertEqual(status, 401)
        self.assertEqual(self.forwarded(), [])

    # ------------------------------------------------------------------ clients
    def test_a_streaming_client_receives_server_sent_events(self) -> None:
        gateway, url = self.gateway()
        status, raw, ctype = self.post(url, gateway.token, {**REQUEST, "stream": True})
        self.assertEqual((status, ctype), (200, "text/event-stream"))
        events = [json.loads(line[6:]) for line in raw.decode("utf-8").splitlines() if line.startswith("data: ")]
        self.assertEqual([e["type"] for e in events], [
            "message_start", "content_block_start", "content_block_delta", "content_block_stop",
            "content_block_start", "content_block_delta", "content_block_stop", "message_delta", "message_stop"])
        self.assertEqual(events[2]["delta"], {"type": "text_delta", "text": "hello"})
        self.assertEqual(json.loads(events[5]["delta"]["partial_json"]), {"action": "read"})
        self.assertEqual(events[7]["delta"]["stop_reason"], "tool_use")
        self.assertNotIn("stream", self.forwarded()[0]["body"])

    def test_a_dry_run_checks_the_shape_and_generates_nothing(self) -> None:
        gateway, url = self.gateway(fake=True)
        status, reply, _ = self.post(url, gateway.token, REQUEST)
        self.assertEqual(status, 200)
        self.assertEqual(reply["stop_reason"], "tool_use")
        self.assertEqual(reply["content"][1]["input"]["action"], "read")
        self.assertEqual([c["argv"] for c in self.forwarded()], [["messages", "count-tokens"]])
        self.assertNotIn("max_tokens", self.forwarded()[0]["body"])
        self.assertEqual((self.entries()[0]["status"], self.entries()[0]["cost_usd"]), ("fake", 0.0))
        later = [self.post(url, gateway.token, REQUEST)[1] for _ in range(5)]
        self.assertEqual(len(later[0]["content"]), 3)  # even steps ask for two tools at once
        self.assertEqual(later[-1]["stop_reason"], "end_turn")
        self.assertTrue(all(c["argv"] == ["messages", "count-tokens"] for c in self.forwarded()))

    def test_the_harness_provider_talks_to_the_gateway(self) -> None:
        gateway, url = self.gateway()
        provider = AnthropicProvider(ProviderConfig(kind="anthropic", model="claude-haiku-5-5",
                                                    base_url=f"{url}/r/wired/v1", api_key_env="SPIDER_GATEWAY_TOKEN"))
        tools = [{"type": "function", "function": {"name": "fs", "description": "files", "parameters": {"type": "object"}}}]
        with mock.patch.dict(os.environ, {"SPIDER_GATEWAY_TOKEN": gateway.token}):
            response = provider.chat([{"role": "system", "content": "rules"}, {"role": "user", "content": "go"}], tools=tools)
        self.assertEqual(response.content, "hello")
        self.assertEqual([c.name for c in response.tool_calls], ["fs"])
        self.assertEqual((response.tokens_in, response.cache_read_tokens), (6000, 3000))
        self.assertEqual(self.entries()[0]["label"], "wired")

    def test_normalising_twice_changes_nothing_more(self) -> None:
        once, _ = normalize_request(REQUEST, GatewayConfig())
        twice, changes = normalize_request(once, GatewayConfig())
        self.assertEqual(once, twice)
        self.assertEqual(changes, ["cache:uniform(client_markers=2)"])


if __name__ == "__main__":
    unittest.main()
