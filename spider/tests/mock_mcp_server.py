#!/usr/bin/env python3
"""Standalone stdio JSON-RPC 2.0 mock MCP server for testing MCPBridge."""

from __future__ import annotations

import json
import sys
from typing import Any

TOOLS: list[dict[str, Any]] = [
    {
        "name": "echo",
        "description": "Echoes back the input text.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "Text to echo"}},
            "required": ["text"],
        },
    },
    {
        "name": "add_numbers",
        "description": "Adds two integers or floating-point numbers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "number", "description": "First number"},
                "b": {"type": "number", "description": "Second number"},
            },
            "required": ["a", "b"],
        },
    },
    {
        "name": "big_dump",
        "description": "Generates a large 400-line payload to test truncation and pagination.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lines": {"type": "integer", "description": "Number of lines to emit"}
            },
        },
    },
]


def _reply(msg_id: Any, result: Any) -> None:
    payload = json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result}, ensure_ascii=False)
    sys.stdout.write(payload + "\n")
    sys.stdout.flush()


def main() -> int:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue

        method = req.get("method")
        msg_id = req.get("id")
        params = req.get("params") or {}

        if method == "notifications/initialized":
            continue
        if msg_id is None:
            continue

        if method == "initialize":
            _reply(
                msg_id,
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "mock-mcp", "version": "0.1.0"},
                },
            )
        elif method == "tools/list":
            _reply(msg_id, {"tools": TOOLS})
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            if name == "echo":
                text = str(args.get("text", ""))
                _reply(msg_id, {"content": [{"type": "text", "text": f"ECHO: {text}"}]})
            elif name == "add_numbers":
                total = float(args.get("a", 0)) + float(args.get("b", 0))
                _reply(msg_id, {"content": [{"type": "text", "text": f"sum={total:g}"}]})
            elif name == "big_dump":
                count = int(args.get("lines", 400))
                body = "\n".join(
                    f"line-{i:04d} value=test-item-{i * 7} status=ok"
                    for i in range(1, count + 1)
                )
                _reply(msg_id, {"content": [{"type": "text", "text": body}]})
            else:
                sys.stdout.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                        }
                    )
                    + "\n"
                )
                sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
