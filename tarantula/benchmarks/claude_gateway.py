#!/usr/bin/env python3
"""Local gateway between the benchmark and the Claude API, with a hard spending cap.

Why it exists
-------------
* **Budget.** Every paid request goes through here. One ledger line per request (the four usage
  fields, the cost), a cap written in the configuration, and a refusal once the cap would be passed.
* **Credentials.** Requests are forwarded with the `ant` command, which holds the login. This file
  never reads, prints or stores a key or a token.
* **Same rules for every client.** The benchmark compares harnesses, so the gateway imposes one model,
  no thinking, one output limit and one caching policy on all of them, and logs what it changed.

It listens on 127.0.0.1 only, on a random port, and asks for a random token generated at start.

    POST http://127.0.0.1:<port>/r/<label>/v1/messages     (label = which run is asking)

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# USD per million tokens. Source: the model catalog of the `claude-api` skill as read on 2026-12-01
# (Claude Haiku 5.5: 0.10 / 0.50 up to a 100K-token prompt, 0.50 / 2.50 above; cache read 0.1x the
# input rate, 5-minute cache write 1.25x, 1-hour cache write 2x). Check them before reusing this file.
PRICES: dict[str, dict[str, float]] = {
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "input_long": 0.50, "output_long": 2.50, "long_from": 100_000},
}
CACHE_READ_FACTOR = 0.1
CACHE_WRITE_5M_FACTOR = 1.25
CACHE_WRITE_1H_FACTOR = 2.0

_SAMPLING_FIELDS = ("temperature", "top_p", "top_k")
_STATUS_BY_ERROR_TYPE = {
    "invalid_request_error": 400, "authentication_error": 401, "billing_error": 402, "permission_error": 403,
    "not_found_error": 404, "request_too_large": 413, "rate_limit_error": 429, "api_error": 500,
    "timeout_error": 504, "overloaded_error": 529,
}
_STDERR_STATUS_RE = re.compile(r":\s(\d{3})\s")
_LABEL_RE = re.compile(r"^/r/([A-Za-z0-9_.-]{1,80})(/v1)?/messages$")


@dataclass(slots=True)
class GatewayConfig:
    """Everything that bounds what the gateway may spend or change."""

    cap_usd: float = 5.0  # hard cap for the whole ledger file, every run included
    ledger_path: Path = Path("claude-ledger.jsonl")
    allowed_models: tuple[str, ...] = ("claude-haiku-5-5",)
    max_tokens_cap: int = 4096
    max_prompt_tokens: int = 90_000  # refuse before the long-prompt rate card applies
    max_requests: int = 20_000
    normalize: bool = True  # False: forward the body as received (conformance checks)
    fake: bool = False  # True: nothing is generated; bodies are validated with the free token counter
    ant_bin: str = "ant"
    upstream_timeout_s: int = 180


def usage_cost(model: str, usage: dict[str, Any]) -> tuple[float, float, int]:
    """Return `(cost in USD, cost if nothing had been cached, total prompt tokens)` for one response."""
    price = PRICES[model]
    uncached = int(usage.get("input_tokens") or 0)
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    cache_write = int(usage.get("cache_creation_input_tokens") or 0)
    output = int(usage.get("output_tokens") or 0)
    breakdown = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    write_1h = int(breakdown.get("ephemeral_1h_input_tokens") or 0)
    write_5m = max(0, cache_write - write_1h)
    prompt_total = uncached + cache_read + cache_write
    long_prompt = prompt_total > price["long_from"]
    rate_in = price["input_long"] if long_prompt else price["input"]
    rate_out = price["output_long"] if long_prompt else price["output"]
    cost = (
        uncached * rate_in
        + cache_read * rate_in * CACHE_READ_FACTOR
        + write_5m * rate_in * CACHE_WRITE_5M_FACTOR
        + write_1h * rate_in * CACHE_WRITE_1H_FACTOR
        + output * rate_out
    ) / 1_000_000
    no_cache = (prompt_total * rate_in + output * rate_out) / 1_000_000
    return cost, no_cache, prompt_total


def worst_case_cost(model: str, body_bytes: int, max_tokens: int) -> tuple[float, int]:
    """Upper bound of what one request can cost, from its size alone: `(USD, estimated prompt tokens)`."""
    price = PRICES[model]
    prompt_tokens = int(body_bytes / 2.5) + 400  # dense code/JSON tokenises at roughly 3 bytes per token
    long_prompt = prompt_tokens > price["long_from"]
    rate_in = price["input_long"] if long_prompt else price["input"]
    rate_out = price["output_long"] if long_prompt else price["output"]
    return (prompt_tokens * rate_in * CACHE_WRITE_5M_FACTOR + max_tokens * rate_out) / 1_000_000, prompt_tokens


def _strip_cache_control(node: Any) -> int:
    """Remove every `cache_control` key below `node`; return how many were removed."""
    removed = 0
    if isinstance(node, dict):
        if "cache_control" in node:
            del node["cache_control"]
            removed += 1
        for value in node.values():
            removed += _strip_cache_control(value)
    elif isinstance(node, list):
        for item in node:
            removed += _strip_cache_control(item)
    return removed


def escape_at_strings(node: Any) -> Any:
    """Copy of a request body in which no string can be taken for a file reference by `ant`.

    The `ant` command line replaces a string value that starts with `@` by the content of the file
    of that name when it exists on this machine (`"@notes.txt"`), anywhere in the body, and fails
    on some others (`"@https://..."`, a decorator at the start of a tool result). A request body
    comes from a harness, so this would let a container make the gateway read a local file and send
    it to the model. A leading backslash is the command line's own escape: it removes it and sends
    the string as it was. One case stays inexact: a string that already starts with a backslash
    followed by `@` loses that backslash, because the command line has no escape for it.
    """
    if isinstance(node, str):
        return chr(92) + node if node.startswith("@") else node
    if isinstance(node, list):
        return [escape_at_strings(item) for item in node]
    if isinstance(node, dict):
        return {key: escape_at_strings(value) for key, value in node.items()}
    return node


def normalize_request(body: dict[str, Any], config: GatewayConfig) -> tuple[dict[str, Any], list[str]]:
    """Apply the benchmark's common rules to a request. Returns `(new body, list of changes made)`."""
    out = json.loads(json.dumps(body))
    changes: list[str] = []
    for name in _SAMPLING_FIELDS:
        if name in out:
            del out[name]
            changes.append(f"removed:{name}")
    if out.get("thinking") != {"type": "disabled"}:
        changes.append("thinking:disabled" if "thinking" not in out else "thinking:replaced")
        out["thinking"] = {"type": "disabled"}
    asked = out.get("max_tokens")
    wanted = min(int(asked), config.max_tokens_cap) if isinstance(asked, int) and asked > 0 else config.max_tokens_cap
    if asked != wanted:
        changes.append(f"max_tokens:{asked}->{wanted}")
    out["max_tokens"] = wanted
    for tool in out.get("tools") or []:
        if isinstance(tool, dict) and "eager_input_streaming" in tool:
            del tool["eager_input_streaming"]  # upstream calls are not streamed
            if "removed:eager_input_streaming" not in changes:
                changes.append("removed:eager_input_streaming")
    # One caching policy for everybody: the client's markers go, then tools + system get a read point
    # and the end of the conversation is cached automatically.
    removed = _strip_cache_control(out)
    system = out.get("system")
    if isinstance(system, str) and system.strip():
        out["system"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    elif isinstance(system, list) and system:
        system[-1] = {**system[-1], "cache_control": {"type": "ephemeral"}}
    out["cache_control"] = {"type": "ephemeral"}
    changes.append(f"cache:uniform(client_markers={removed})")
    return out, changes


def _fake_arguments(schema: dict[str, Any]) -> dict[str, Any]:
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    args: dict[str, Any] = {}
    for name in schema.get("required") or []:
        spec = props.get(name) if isinstance(props.get(name), dict) else {}
        if spec.get("enum"):
            args[name] = spec["enum"][0]
        elif spec.get("type") == "integer":
            args[name] = 1
        elif spec.get("type") == "boolean":
            args[name] = False
        elif spec.get("type") == "array":
            args[name] = ["x"]
        elif spec.get("type") == "object":
            args[name] = {}
        else:
            args[name] = "x"
    return args


FAKE_TOOL_STEPS = 5
# Arguments that make the usual tools succeed, so that dry-run histories hold real results as well
# as errors (both shapes have to be accepted by the API).
_FAKE_KNOWN_ARGS: dict[str, dict[str, Any]] = {
    "fs": {"action": "read", "path": "src/auth/jwt_validator.py"},
    "read": {"path": "src/auth/jwt_validator.py"},
    "exec": {"command": "ls"},
    "bash": {"command": "ls"},
    "plan": {"steps": ["look", "report"], "verify_command": "ls"},
}


def fake_response(body: dict[str, Any], seq: int, input_tokens: int) -> dict[str, Any]:
    """A scripted reply for dry runs: tool calls first (to build realistic histories), then text.

    `seq` counts the tool-bearing requests of the run: 1 to FAKE_TOOL_STEPS answer with tool calls
    (two at once on even steps), later ones with a final text.
    """
    tools = [t for t in (body.get("tools") or []) if isinstance(t, dict) and t.get("name")]
    content: list[dict[str, Any]] = []
    stop_reason = "end_turn"
    if tools and seq <= FAKE_TOOL_STEPS:
        content.append({"type": "text", "text": "Looking at the project."})
        first = tools[(seq - 1) % len(tools)]
        picks = [first] if seq % 2 else [first, tools[seq % len(tools)]]
        for i, tool in enumerate(picks):
            content.append(
                {
                    "type": "tool_use",
                    "id": f"toolu_fake{seq}{i}{secrets.token_hex(4)}",
                    "name": tool["name"],
                    "input": dict(_FAKE_KNOWN_ARGS.get(tool["name"]) or _fake_arguments(tool.get("input_schema") or {})),
                }
            )
        stop_reason = "tool_use"
    else:
        content.append({"type": "text", "text": "Dry run finished: nothing was generated."})
    return {
        "id": f"msg_fake_{secrets.token_hex(6)}", "type": "message", "role": "assistant",
        "model": body.get("model"), "content": content, "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": input_tokens, "cache_creation_input_tokens": 0,
                  "cache_read_input_tokens": 0, "output_tokens": 20},
    }


def sse_events(message: dict[str, Any]) -> bytes:
    """Replay a complete message as the server-sent events a streaming client expects."""

    def event(name: str, data: dict[str, Any]) -> bytes:
        return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")

    usage = dict(message.get("usage") or {})
    start = {**message, "content": [], "stop_reason": None, "stop_sequence": None,
             "usage": {**usage, "output_tokens": 0}}
    chunks = [event("message_start", {"type": "message_start", "message": start})]
    for index, block in enumerate(message.get("content") or []):
        kind = block.get("type")
        if kind == "text":
            opening = {"type": "text", "text": ""}
            deltas = [{"type": "text_delta", "text": str(block.get("text") or "")}]
        elif kind == "tool_use":
            opening = {"type": "tool_use", "id": block.get("id"), "name": block.get("name"), "input": {}}
            deltas = [{"type": "input_json_delta", "partial_json": json.dumps(block.get("input") or {}, ensure_ascii=False)}]
        elif kind == "thinking":
            opening = {"type": "thinking", "thinking": "", "signature": ""}
            deltas = [{"type": "thinking_delta", "thinking": str(block.get("thinking") or "")},
                      {"type": "signature_delta", "signature": str(block.get("signature") or "")}]
        else:
            opening, deltas = dict(block), []
        chunks.append(event("content_block_start", {"type": "content_block_start", "index": index, "content_block": opening}))
        for delta in deltas:
            chunks.append(event("content_block_delta", {"type": "content_block_delta", "index": index, "delta": delta}))
        chunks.append(event("content_block_stop", {"type": "content_block_stop", "index": index}))
    chunks.append(
        event(
            "message_delta",
            {"type": "message_delta",
             "delta": {"stop_reason": message.get("stop_reason"), "stop_sequence": message.get("stop_sequence")},
             "usage": usage},
        )
    )
    chunks.append(event("message_stop", {"type": "message_stop"}))
    return b"".join(chunks)


@dataclass(slots=True)
class Gateway:
    """The server, its ledger and its running total."""

    config: GatewayConfig
    token: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    server: ThreadingHTTPServer | None = None
    cap_reached: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _spent: float = 0.0
    _reserved: float = 0.0
    _requests: int = 0
    _seq: dict[str, int] = field(default_factory=dict)
    _tool_seq: dict[str, int] = field(default_factory=dict)

    # ------------------------------------------------------------------ ledger
    def load_ledger(self) -> None:
        """Start from what the ledger already holds: the cap covers the file, not one process."""
        self._spent = 0.0
        self._requests = 0
        path = self.config.ledger_path
        if not path.exists():
            return
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            self._spent += float(entry.get("cost_usd") or 0.0)
            self._requests += 1

    @property
    def spent_usd(self) -> float:
        with self._lock:
            return self._spent

    def _write(self, entry: dict[str, Any]) -> None:
        self.config.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.config.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    # ------------------------------------------------------------------ upstream (the `ant` command)
    def _ant(self, subcommand: list[str], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        env = {k: v for k, v in os.environ.items()
               if k not in {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"}}
        try:
            done = subprocess.run(
                [self.config.ant_bin, *subcommand, "--format", "json", "--format-error", "json"],
                input=json.dumps(escape_at_strings(body), ensure_ascii=False), capture_output=True, text=True,
                timeout=self.config.upstream_timeout_s, env=env,
            )
        except subprocess.TimeoutExpired:
            return 504, {"type": "error", "error": {"type": "timeout_error", "message": "gateway: upstream timeout"}}
        except OSError as exc:
            return 502, {"type": "error", "error": {"type": "api_error", "message": f"gateway: cannot run ant: {exc}"}}
        try:
            data = json.loads(done.stdout) if done.stdout.strip() else {}
        except json.JSONDecodeError:
            data = {}
        if done.returncode == 0 and isinstance(data, dict) and data.get("type") != "error":
            return 200, data
        if not isinstance(data, dict) or data.get("type") != "error":
            message = (done.stderr or done.stdout or "no output").strip()[:300]
            data = {"type": "error", "error": {"type": "api_error", "message": f"gateway: {message}"}}
        match = _STDERR_STATUS_RE.search(done.stderr or "")
        status = int(match.group(1)) if match else _STATUS_BY_ERROR_TYPE.get(str(data["error"].get("type")), 500)
        return status, data

    # ------------------------------------------------------------------ one request
    def handle(self, label: str, body: dict[str, Any]) -> tuple[int, dict[str, Any], bool]:
        """Process one Messages request. Returns `(http status, json body, client asked for a stream)`."""
        started = time.time()
        wants_stream = bool(body.get("stream"))
        with self._lock:
            self._seq[label] = seq = self._seq.get(label, 0) + 1
        entry: dict[str, Any] = {
            "ts": round(started, 3), "label": label, "seq": seq, "model": body.get("model"),
            "n_tools": len(body.get("tools") or []), "n_messages": len(body.get("messages") or []),
            "stream": wants_stream, "cost_usd": 0.0,
        }

        def refuse(status: int, kind: str, message: str, outcome: str) -> tuple[int, dict[str, Any], bool]:
            entry.update({"status": outcome, "http_status": status, "error": message[:300],
                          "latency_s": round(time.time() - started, 3)})
            with self._lock:
                self._write(entry)
            return status, {"type": "error", "error": {"type": kind, "message": f"gateway: {message}"}}, wants_stream

        model = str(body.get("model") or "")
        if model not in self.config.allowed_models or model not in PRICES:
            return refuse(400, "invalid_request_error", f"model {model!r} is not allowed here", "refused_model")

        changes: list[str] = []
        outgoing = dict(body)
        outgoing.pop("stream", None)
        if self.config.normalize:
            outgoing, changes = normalize_request(outgoing, self.config)
        entry["changes"] = changes
        max_tokens = int(outgoing.get("max_tokens") or self.config.max_tokens_cap)
        worst, est_prompt = worst_case_cost(model, len(json.dumps(outgoing, ensure_ascii=False).encode("utf-8")), max_tokens)
        if est_prompt > self.config.max_prompt_tokens:
            return refuse(413, "request_too_large", f"prompt of about {est_prompt} tokens is above the limit of "
                          f"{self.config.max_prompt_tokens}", "refused_size")

        if self.config.fake:
            probe = {k: v for k, v in outgoing.items()
                     if k in {"model", "messages", "system", "tools", "thinking", "tool_choice"}}
            status, counted = self._ant(["messages", "count-tokens"], probe)
            if status != 200:
                entry.update({"status": "shape_error", "http_status": status,
                              "error": str(counted.get("error", {}).get("message"))[:400],
                              "latency_s": round(time.time() - started, 3)})
                with self._lock:
                    self._write(entry)
                return status, counted, wants_stream
            with self._lock:
                if outgoing.get("tools"):
                    self._tool_seq[label] = self._tool_seq.get(label, 0) + 1
                tool_seq = self._tool_seq.get(label, 0)
            reply = fake_response(outgoing, tool_seq, int(counted.get("input_tokens") or 0))
            entry.update({"status": "fake", "http_status": 200, "input_tokens": reply["usage"]["input_tokens"],
                          "output_tokens": 0, "latency_s": round(time.time() - started, 3)})
            with self._lock:
                self._write(entry)
            return 200, reply, wants_stream

        with self._lock:
            over_cap = self._spent + self._reserved + worst > self.config.cap_usd
            over_count = self._requests >= self.config.max_requests
            if not (over_cap or over_count):
                self._reserved += worst
                self._requests += 1
        if over_cap or over_count:
            self.cap_reached = True
            reason = (f"spending cap of {self.config.cap_usd:.2f} USD would be passed "
                      f"(spent {self.spent_usd:.4f})" if over_cap else "request cap reached")
            # 402, not 429: clients retry a rate limit, and nothing here will heal by waiting.
            return refuse(402, "billing_error", reason, "refused_cap")

        status, data = self._ant(["messages", "create"], outgoing)
        usage = data.get("usage") if status == 200 and isinstance(data.get("usage"), dict) else {}
        cost, no_cache, prompt_total = usage_cost(model, usage) if usage else (0.0, 0.0, 0)
        entry.update({
            "status": "ok" if status == 200 else "upstream_error", "http_status": status,
            "input_tokens": int(usage.get("input_tokens") or 0),
            "cache_creation_input_tokens": int(usage.get("cache_creation_input_tokens") or 0),
            "cache_read_input_tokens": int(usage.get("cache_read_input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
            "prompt_tokens": prompt_total, "cost_usd": round(cost, 8), "cost_no_cache_usd": round(no_cache, 8),
            "stop_reason": data.get("stop_reason"), "request_id": data.get("id") or data.get("request_id"),
            "latency_s": round(time.time() - started, 3),
        })
        if status != 200:
            entry["error"] = str((data.get("error") or {}).get("message"))[:400]
        with self._lock:
            self._reserved = max(0.0, self._reserved - worst)
            self._spent += cost
            self._write(entry)
        return status, data, wants_stream

    # ------------------------------------------------------------------ server
    def start(self, port: int = 0) -> str:
        """Start listening on 127.0.0.1 and return the base URL."""
        self.load_ledger()
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:  # noqa: N802
                given = self.headers.get("x-api-key") or ""
                bearer = self.headers.get("Authorization") or ""
                if not (secrets.compare_digest(given, gateway.token)
                        or secrets.compare_digest(bearer, f"Bearer {gateway.token}")):
                    self._send_json(401, {"type": "error", "error": {"type": "authentication_error",
                                                                     "message": "gateway: wrong or missing token"}})
                    return
                path = self.path.split("?", 1)[0]
                match = _LABEL_RE.match(path)
                if path == "/v1/messages":
                    label = "default"
                elif match:
                    label = match.group(1)
                else:
                    self._send_json(404, {"type": "error", "error": {"type": "not_found_error",
                                                                     "message": f"gateway: no route {path}"}})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(body, dict):
                        raise ValueError("body is not an object")
                except (ValueError, UnicodeDecodeError) as exc:
                    self._send_json(400, {"type": "error", "error": {"type": "invalid_request_error",
                                                                     "message": f"gateway: bad JSON body ({exc})"}})
                    return
                status, payload, wants_stream = gateway.handle(label, body)
                if status == 200 and wants_stream:
                    raw = sse_events(payload)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self._send_json(status, payload)

            def log_message(self, fmt: str, *args: Any) -> None:  # silence the default access log
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


def summarize_ledger(path: Path) -> dict[str, Any]:
    """Totals of a ledger file, overall and per label."""
    totals: dict[str, Any] = {"requests": 0, "ok": 0, "cost_usd": 0.0, "cost_no_cache_usd": 0.0,
                              "prompt_tokens": 0, "cache_read": 0, "cache_write": 0, "output_tokens": 0, "by_status": {}}
    if not path.exists():
        return totals
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        totals["requests"] += 1
        totals["by_status"][e.get("status")] = totals["by_status"].get(e.get("status"), 0) + 1
        if e.get("status") != "ok":
            continue
        totals["ok"] += 1
        totals["cost_usd"] += float(e.get("cost_usd") or 0)
        totals["cost_no_cache_usd"] += float(e.get("cost_no_cache_usd") or 0)
        totals["prompt_tokens"] += int(e.get("prompt_tokens") or 0)
        totals["cache_read"] += int(e.get("cache_read_input_tokens") or 0)
        totals["cache_write"] += int(e.get("cache_creation_input_tokens") or 0)
        totals["output_tokens"] += int(e.get("output_tokens") or 0)
    totals["cost_usd"] = round(totals["cost_usd"], 6)
    totals["cost_no_cache_usd"] = round(totals["cost_no_cache_usd"], 6)
    return totals


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ledger", required=True, help="JSONL file; the cap applies to everything it holds")
    parser.add_argument("--cap-usd", type=float, default=5.0)
    parser.add_argument("--summary", action="store_true", help="print the ledger totals and exit")
    parser.add_argument("--fake", action="store_true", help="dry run: nothing generated, bodies validated for free")
    parser.add_argument("--strict", action="store_true", help="forward bodies untouched (conformance checks)")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args(argv)
    ledger = Path(args.ledger)
    if args.summary:
        print(json.dumps(summarize_ledger(ledger), ensure_ascii=False, indent=2))
        return 0
    if shutil.which("ant") is None:
        print("The `ant` command is not on PATH.", file=sys.stderr)
        return 2
    gateway = Gateway(GatewayConfig(cap_usd=args.cap_usd, ledger_path=ledger, fake=args.fake, normalize=not args.strict))
    url = gateway.start(args.port)
    # The token only opens this local process: it is not a credential of any service.
    print(json.dumps({"url": url, "token": gateway.token, "cap_usd": args.cap_usd, "spent_usd": round(gateway.spent_usd, 6)}), flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        gateway.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
