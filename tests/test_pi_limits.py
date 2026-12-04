from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from mygalia.bancs.benchmark import compare_pi
from mygalia.models import ModelError, Usage
from mygalia.pi import PI_REMOTE_INPUT, RemotePiBridge, _PiContextTrace
from mygalia.pi_entry import Relay


class PiLimitsTest(unittest.TestCase):
    def test_bridge_records_an_oversized_request_without_contacting_provider(self):
        bridge = object.__new__(RemotePiBridge)
        bridge.frontier = Mock()
        bridge.frontier.usage = Usage()
        bridge.original_usage = Usage()
        bridge.output = 2400
        bridge.context_trace = _PiContextTrace()
        self.assertEqual(bridge.relay({"system": "x" * (PI_REMOTE_INPUT - 13)}, False, "", {}, Mock()),
                         {"request_too_large": True})
        self.assertEqual(bridge.limit_reason, "bridge_input_bytes")
        bridge.frontier.account.assert_not_called()
        rejected, = bridge.context_trace.rejections
        self.assertEqual(rejected["request_bytes"], PI_REMOTE_INPUT + 1)
        self.assertEqual(rejected["compact_request_bytes"], PI_REMOTE_INPUT)
        self.assertGreater(rejected["system_bytes"], 0)
        self.assertEqual(rejected["tools_bytes"], 0)
        self.assertEqual(rejected["message_bytes"], 0)
        self.assertEqual(bridge.context_trace.requests, [])
        bridge.context_trace = None

        bridge.frontier.account.return_value = {"stream": False}
        self.assertEqual(bridge.relay({"system": "brief"}, False, "", {}, Mock()), {"stream": False})
        self.assertEqual(bridge.frontier.account.call_args.kwargs, {"output_tokens": 2400})
        self.assertEqual(bridge.limit_reason, "bridge_input_bytes")

    def test_isolated_relay_signals_native_pi_overflow(self):
        request = object.__new__(Relay)
        request.headers = {"Content-Length": "2"}
        request.path = "/v1/messages"
        request.server = Mock(endpoint=request.path, timeout=1)
        request.rfile = BytesIO(b"{}")
        request.respond = Mock()
        with patch("mygalia.pi_entry.bridge", return_value={"request_too_large": True}):
            request.do_POST()
        status, content_type, body = request.respond.call_args.args
        self.assertEqual((status, content_type), (413, "application/json"))
        self.assertIn(b'"type": "request_too_large"', body)

    def test_bridge_input_limit_cannot_count_as_gamma_win(self):
        usage = {"calls": 3, "tokens": 1000, "uncertain": 0}
        gamma = {"oracle_pass": True, "status": "verified", "frontier": usage}
        pi = {"oracle_pass": False, "status": "budget", "frontier": usage,
              "native_termination": {"limit_reason": "bridge_input_bytes"}}
        report = compare_pi({("synthetic", 1): {"gamma": gamma, "pi": pi}}, full=True)
        self.assertEqual(report["bridge_input_limited"], 1)
        self.assertEqual(report["comparable_pairs"], 0)
        self.assertEqual(report["gamma_only"], 0)
        self.assertFalse(report["higher_verified_success_in_sample"])

    def test_upstream_http_status_does_not_expose_provider_error_body(self):
        bridge = object.__new__(RemotePiBridge)
        bridge.frontier = Mock(provider="anthropic", usage=Usage())
        bridge.frontier.account.side_effect = lambda _size, request, *, output_tokens: request()
        bridge.original_usage = Usage()
        bridge.timeout = 1
        bridge.output = 2400
        error = HTTPError("https://example.invalid", 400, "synthetic fixture detail", {}, BytesIO(b"contents"))
        with patch("mygalia.pi.HTTP.open", side_effect=error):
            with self.assertRaises(ModelError) as caught:
                bridge.relay({"system": "brief"}, False, "https://example.invalid", {}, Mock())
        self.assertEqual(str(caught.exception), "anthropic returned HTTP 400 to Pi")

    def test_context_trace_tracks_wire_splits_repeated_reads_and_cache_without_leaks(self):
        trace = _PiContextTrace()
        msg1 = {"role": "user", "content": "Inspect the private policy."}
        msg2 = {"role": "assistant", "content": [
            {"type": "tool_use", "id": "call-r1", "name": "read", "input": {"path": "./docs/rules.md"}},
            {"type": "tool_use", "id": "call-b1", "name": "bash", "input": {"command": "pwd"}},
        ]}
        msg3 = {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "call-r1", "content": "secret rule body"},
            {"type": "tool_result", "tool_use_id": "call-b1", "content": "secret rule body"},
        ]}
        payload1 = {"system": "system prompt", "tools": [{"name": "read"}], "messages": [msg1, msg2, msg3]}
        body1 = json.dumps(payload1, ensure_ascii=False).encode()
        trace.observe(payload1, body1, Usage(input=120, output=15, cached=80, cache_write=40))

        msg4 = {"role": "assistant", "content": [
            {"type": "tool_use", "id": "call-r2", "name": "read", "input": {"path": "/work/docs/rules.md"}},
            {"type": "tool_use", "id": "call-r3", "name": "read", "input": {"path": "docs/rules.md", "offset": 10}},
        ]}
        msg5 = {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "call-r2", "content": "secret rule body"},
            {"type": "tool_result", "tool_use_id": "call-r3", "content": "tail lines"},
        ]}
        payload2 = {"system": "system prompt", "tools": [{"name": "read"}], "messages": [msg1, msg2, msg3, msg4, msg5]}
        body2 = json.dumps(payload2, ensure_ascii=False).encode()
        trace.observe(payload2, body2, Usage(input=140, output=20, cached=110, cache_write=25))

        report = trace.report()
        first, second = report["measured"]
        self.assertGreater(first["system_bytes"], 0)
        self.assertGreater(first["tools_bytes"], 0)
        self.assertGreater(first["message_bytes"], 0)
        self.assertEqual(first["unchanged_message_prefix_bytes"], 0)
        self.assertGreater(second["unchanged_message_prefix_bytes"], 0)
        self.assertEqual(first["duplicate_tool_result_content_bytes"], len(json.dumps("secret rule body").encode()))
        self.assertEqual(first["tool_result_counts_by_name"]["read"], 1)
        self.assertEqual(first["tool_result_counts_by_name"]["bash"], 1)
        self.assertEqual(second["tool_result_counts_by_name"]["read"], 3)
        self.assertEqual(second["repeated_read_path_calls"], 2)
        self.assertEqual(second["repeated_read_selector_calls"], 1)
        self.assertEqual(report["summary"], {
            "requests": 2,
            "bridge_rejections": 0,
            "max_request_bytes": len(body2),
            "total_request_bytes": len(body1) + len(body2),
            "total_new_tool_result_content_bytes": (
                first["new_tool_result_content_bytes"] + second["new_tool_result_content_bytes"]
            ),
            "max_duplicate_tool_result_content_bytes": second["duplicate_tool_result_content_bytes"],
            "max_repeated_read_path_calls": 2,
            "max_repeated_read_selector_calls": 1,
            "total_input_tokens": 260,
            "total_output_tokens": 35,
            "total_cache_read_tokens": 190,
            "total_cache_write_tokens": 65,
        })
        serialized = json.dumps(report, ensure_ascii=False)
        for private in ("docs/rules.md", "secret rule body", "tail lines", "call-r1", "call-r2", "call-r3", "call-b1"):
            self.assertNotIn(private, serialized)

