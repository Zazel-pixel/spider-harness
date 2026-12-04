"""Tests of workbench/gateway.py: what it adds to the benchmark gateway. Offline (stand-in `ant`)."""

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

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "workbench"))  # the workbench sits at the repository root

import gateway as wb  # noqa: E402

FAKE_ANT = r'''#!/usr/bin/env python3
import json, os, sys
body = json.load(sys.stdin)
with open(os.environ["FAKE_ANT_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:3], "body": body}) + "\n")
if sys.argv[1:3] == ["messages", "count-tokens"]:
    print(json.dumps({"input_tokens": 77}))
    sys.exit(0)
if "context_management" in body:
    print(json.dumps({"type": "error", "error": {"type": "invalid_request_error",
                      "message": "context_management: Extra inputs are not permitted"}}))
    sys.stderr.write('POST "https://api.anthropic.com/v1/messages": 400 Bad Request\n')
    sys.exit(1)
print(json.dumps({"id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
    "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "stop_sequence": None,
    "usage": {"input_tokens": 100, "output_tokens": 10}}))
'''

REQUEST = {
    "model": "claude-haiku-5-5", "max_tokens": 64000, "context_management": {"edits": []},
    "tools": [{"type": "web_search_20260209", "name": "web_search"},
              {"name": "bash", "input_schema": {"type": "object"}}],
    "messages": [{"role": "user", "content": "customer alba.aubrac1@example.org"},
                 {"role": "system", "content": [], "output_config": {"effort": "low"}}],
}


class WorkbenchGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        ant = self.dir / "ant"
        ant.write_text(FAKE_ANT, encoding="utf-8")
        ant.chmod(ant.stat().st_mode | stat.S_IXUSR)
        self.log = self.dir / "ant.log"
        patcher = mock.patch.dict(os.environ, {"FAKE_ANT_LOG": str(self.log)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.gateway = wb.Gateway(wb.GatewayConfig(ledger_path=self.dir / "ledger.jsonl", ant_bin=str(ant),
                                                   cap_usd=1.0, max_tokens_cap=8192, capture_dir=self.dir / "capture"))
        self.url = self.gateway.start()
        self.addCleanup(self.gateway.stop)

    def post(self, path: str, body: dict) -> tuple[int, dict]:
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json", "x-api-key": self.gateway.token}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            data = json.loads(exc.read())
            exc.close()
            return exc.code, data

    def forwarded(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_fields_the_api_refuses_are_dropped_and_the_request_goes_through(self) -> None:
        status, reply = self.post("/r/run1/v1/messages?beta=true", REQUEST)
        self.assertEqual(status, 200)
        self.assertEqual(reply["content"][0]["text"], "ok")
        first, second = [c["body"] for c in self.forwarded()]
        self.assertIn("context_management", first)
        self.assertNotIn("context_management", second)  # dropped after the API said it was not permitted
        self.assertEqual([t["name"] for t in second["tools"]], ["bash"])  # the server-side tool is gone
        self.assertEqual([m["role"] for m in second["messages"]], ["user"])  # the empty system message too
        self.assertEqual(second["max_tokens"], 8192)
        entry = json.loads((self.dir / "ledger.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertIn("removed:context_management(refused by the API)", entry["changes"])
        self.assertIn("removed:server_tools(1)", entry["changes"])
        self.assertEqual(entry["status"], "ok")

    def test_outgoing_bodies_are_captured_for_the_privacy_test(self) -> None:
        self.post("/r/run2/v1/messages", REQUEST)
        captured = sorted((self.dir / "capture" / "run2").glob("*.json"))
        self.assertEqual(len(captured), 1)
        self.assertIn("alba.aubrac1@example.org", captured[0].read_text(encoding="utf-8"))

    def test_token_counting_is_forwarded_and_costs_nothing(self) -> None:
        status, reply = self.post("/r/run3/v1/messages/count_tokens", REQUEST)
        self.assertEqual((status, reply), (200, {"input_tokens": 77}))
        self.assertEqual(self.forwarded()[0]["argv"], ["messages", "count-tokens"])
        self.assertNotIn("max_tokens", self.forwarded()[0]["body"])
        self.assertEqual(self.gateway.spent_usd, 0.0)

    def test_it_refuses_to_listen_on_every_interface(self) -> None:
        open_gateway = wb.Gateway(wb.GatewayConfig(ledger_path=self.dir / "other.jsonl", bind_host="0.0.0.0"))
        with self.assertRaises(ValueError):
            open_gateway.start()


class FileReferenceTests(unittest.TestCase):
    """`ant` reads the file named by a string that starts with `@`: the gateway must not let it."""

    def test_every_string_that_starts_with_an_at_sign_is_escaped(self) -> None:
        bs = chr(92)
        body = {"model": "m", "system": "@/etc/hostname",
                "messages": [{"role": "user", "content": "@notes.txt"},
                             {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "x", "input": {"path": "@a", "n": 3}}]},
                             {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "@decorator" + chr(10) + "class A: pass"},
                                                          {"type": "text", "text": "mail me @home, not @work"}]}]}
        out = wb.escape_at_strings(body)
        self.assertEqual(out["system"], bs + "@/etc/hostname")
        self.assertEqual(out["messages"][0]["content"], bs + "@notes.txt")
        self.assertEqual(out["messages"][1]["content"][0]["input"], {"path": bs + "@a", "n": 3})
        self.assertTrue(out["messages"][2]["content"][0]["content"].startswith(bs + "@decorator"))
        self.assertEqual(out["messages"][2]["content"][1]["text"], "mail me @home, not @work")  # only a leading @ matters
        self.assertEqual(body["system"], "@/etc/hostname")  # the caller's body is not modified

    def test_the_body_handed_to_ant_is_the_escaped_one(self) -> None:
        import inspect

        self.assertIn("escape_at_strings(body)", inspect.getsource(wb.Gateway._ant))


if __name__ == "__main__":
    unittest.main()
