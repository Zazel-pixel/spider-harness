"""Isolated Pi launcher: locally relay only benchmark chat and checks."""

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path, PurePosixPath
import socket
import subprocess
import sys
import threading
from urllib.parse import urlsplit

MAX_WIRE = 1_400_000
SUMMARY_LIMIT = 4000
# Leave Pi enough history to summarize within the capped remote transport.
REMOTE_KEEP_RECENT_TOKENS = 3000
READ_SELECTOR_LIMIT = 2
READ_COUNT_LIMIT = 1_024
READ_COUNT_FIELDS = ("read_starts", "eligible_read_starts", "successful_text_reads")


def _read_integer(value):
    """Mirror only the decimal integer coercion used by Pi for native read ranges."""
    if type(value) is int:
        return value
    if isinstance(value, str) and 1 <= len(value) <= 8 and value.isascii() and value.isdecimal():
        return int(value)
    return None


def read_selector(raw_path, offset):
    """Translate a native Pi read into a workspace-relative selector without following aliases."""
    if (not isinstance(raw_path, str) or not raw_path or len(raw_path) > 400
            or not raw_path.isprintable() or "\\" in raw_path
            or raw_path.startswith(("@", "~", "file://"))
            or type(offset) is not int or not 1 <= offset <= 2_000_000):
        return None
    path = PurePosixPath(raw_path)
    if ".." in path.parts:
        return None
    if path.is_absolute():
        if not path.is_relative_to("/work"):
            return None
        path = path.relative_to("/work")
    return (path.as_posix(), offset) if path.parts else None


class RecentNativeReads:
    def __init__(self, allowed_paths):
        self.allowed_paths = frozenset(allowed_paths)
        self.pending = {}
        self.selectors = []
        self.counts = dict.fromkeys(READ_COUNT_FIELDS, 0)

    def _count(self, field):
        self.counts[field] = min(self.counts[field] + 1, READ_COUNT_LIMIT)

    def observe(self, event):
        event_type = event["type"]
        read = event.get("toolName") == "read"
        successful = read and event_type == "tool_execution_end" and _successful_text_read(event)
        if read and event_type == "tool_execution_start":
            self._count("read_starts")
        if successful:
            self._count("successful_text_reads")
        ident = event.get("toolCallId")
        if not isinstance(ident, str) or not 0 < len(ident) <= 120:
            return
        if event_type == "tool_execution_start":
            if ident in self.pending:
                self.pending[ident] = None
                return
            if not read:
                return
            args = event.get("args")
            if not isinstance(args, dict):
                return
            limit = args.get("limit")
            if limit is not None and (_read_integer(limit) or 0) <= 0:
                return
            offset = args.get("offset")
            selector = read_selector(args.get("path"), 1 if offset is None else _read_integer(offset))
            if selector and selector[0] in self.allowed_paths:
                self._count("eligible_read_starts")
                if len(self.pending) < 16:
                    self.pending[ident] = selector
        elif event_type == "tool_execution_end":
            selector = self.pending.pop(ident, None)
            if selector and successful:
                if selector in self.selectors:
                    self.selectors.remove(selector)
                self.selectors.insert(0, selector)
                del self.selectors[READ_SELECTOR_LIMIT:]


def _successful_text_read(event):
    result = event.get("result")
    if event.get("isError") is not False or not isinstance(result, dict):
        return False
    blocks = result.get("content")
    if not isinstance(blocks, list) or len(blocks) != 1 or not isinstance(blocks[0], dict):
        return False
    block, = blocks
    text = block.get("text")
    if block.get("type") != "text" or not isinstance(text, str) or not text:
        return False
    details = result.get("details")
    if isinstance(details, dict):
        truncation = details.get("truncation")
        if isinstance(truncation, dict) and truncation.get("firstLineExceedsLimit") is True:
            return False
        if details.get("gammaPagedOutput") is True and text.lstrip("\n").startswith("[Output paged."):
            return False
    return True


def bridge(payload, timeout):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(timeout)
        connection.connect("/bridge/ollama.sock")
        connection.sendall(json.dumps(payload).encode() + b"\n")
        with connection.makefile("rb") as source:
            answer = json.loads(source.readline(MAX_WIRE))
    if "error" in answer:
        raise ValueError(answer["error"])
    return answer


class Relay(BaseHTTPRequestHandler):
    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", 0))
            if urlsplit(self.path).path != self.server.endpoint or not 1 <= size <= 380_000:
                raise ValueError("The benchmark relay serves bounded local chat only")
            payload = json.loads(self.rfile.read(size))
            reply = bridge({"operation": "pi_chat", "body": payload}, self.server.timeout)
            if reply.get("request_too_large") is True:
                body = json.dumps({"error": {"type": "request_too_large",
                                             "message": "Pi bridge input exceeds the byte limit"}}).encode()
                self.respond(413, "application/json", body)
                return
            body = base64.b64decode(reply["body"], validate=True)
        except (OSError, ValueError) as error:
            body = json.dumps({"error": {"message": str(error)}}).encode()
            self.respond(400, "application/json", body)
            return
        self.respond(200, "text/event-stream" if reply["stream"] else "application/json", body)

    def respond(self, code, content_type, body):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


def run(request):
    agent_dir = Path("/tmp/pi")
    agent_dir.mkdir()
    with ThreadingHTTPServer(("127.0.0.1", 0), Relay) as server:
        server.timeout = request["timeout"]
        model = request["model"]
        remote = request["provider"] != "ollama"
        provider = "gamma-bench" if remote else "ollama"
        api, endpoint, suffix = {
            "ollama": ("openai-completions", "/v1/chat/completions", "/v1"),
            "openai": ("openai-responses", "/v1/responses", "/v1"),
            "anthropic": ("anthropic-messages", "/v1/messages", ""),
        }[request["provider"]]
        server.endpoint = endpoint
        (agent_dir / "models.json").write_text(json.dumps({
            "providers": {provider: {
                "baseUrl": f"http://127.0.0.1:{server.server_port}{suffix}",
                "api": api,
                "apiKey": "local-bridge", "compat": {"supportsDeveloperRole": remote},
                "models": [{"id": model, "name": model, "reasoning": remote,
                            "contextWindow": request["context"], "maxTokens": request["output"]}],
            }},
        }), encoding="utf-8")
        # Pi normally reserves 16,384 tokens. Keep that default on Haiku, and
        # scale it only for comparison models with smaller context windows.
        compaction = {}
        if remote:
            compaction["keepRecentTokens"] = REMOTE_KEEP_RECENT_TOKENS
        if request["context"] < 65_536:
            compaction["reserveTokens"] = request["context"] // 4
        if compaction:
            (agent_dir / "settings.json").write_text(json.dumps({
                "compaction": compaction,
            }), encoding="utf-8")
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1})
        thread.start()
        stop_reason, summary, summary_truncated = None, "", False
        overflow_compactions = 0
        paged_tool_results = 0
        read_paths = request.get("read_handoff_paths")
        reads = RecentNativeReads(read_paths) if isinstance(read_paths, list) else None
        try:
            command = ["/node", request["cli"], "--offline", "--no-session",
                       "--no-extensions", "--no-skills", "--no-prompt-templates", "--no-themes",
                       "--tools", "read,bash,edit,write,grep,find,ls",
                       "--no-context-files", "--provider", provider, "--model", model, "--thinking",
                       "low" if remote else "off", "--mode", "json", "-p", request["task"]]
            environment = {**os.environ, "PI_CODING_AGENT_DIR": str(agent_dir), "PI_TELEMETRY": "0"}
            if request.get("delegate_timeout") is not None:
                tool_list = command.index("--tools") + 1
                command[tool_list] += ",delegate_qwen"
                command[2:2] = ["--extension", "/pi-qwen.ts"]
                environment["GAMMA_PI_WORKER_TIMEOUT"] = str(request["delegate_timeout"])
            if request.get("paged_output"):
                command[2:2] = ["--extension", "/pi-paged-output.ts"]
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  stdin=subprocess.DEVNULL, env=environment, text=True) as process:
                for line in process.stdout:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        print(line[:1000].strip())
                        continue
                    if not isinstance(event, dict):
                        continue
                    if reads is not None and event.get("type") in {"tool_execution_start", "tool_execution_end"}:
                        reads.observe(event)
                    if event.get("type") == "message_end":
                        message = event.get("message", {})
                        if message.get("role") != "assistant":
                            continue
                        stop_reason = message.get("stopReason")
                        text = "".join(item.get("text", "") for item in message.get("content", [])
                                       if item.get("type") == "text")
                        final_text = message.get("errorMessage") or text
                        summary = final_text[:SUMMARY_LIMIT]
                        summary_truncated = len(final_text) > SUMMARY_LIMIT
                    if (event.get("type") == "compaction_end" and event.get("reason") == "overflow"
                            and event.get("result")):
                        overflow_compactions += 1
                    if event.get("type") == "tool_execution_end":
                        tool_result = event.get("result")
                        details = tool_result.get("details") if isinstance(tool_result, dict) else None
                        if isinstance(details, dict) and details.get("gammaPagedOutput") is True:
                            paged_tool_results += 1
                    if event.get("type") == "agent_end":
                        print("GAMMA_PI_RESULT:" + json.dumps({
                            "stop_reason": stop_reason, "summary": summary,
                            "summary_truncated": summary_truncated,
                            "overflow_compactions": overflow_compactions,
                            "paged_tool_results": paged_tool_results,
                            **({"read_selectors": reads.selectors, "read_handoff_counts": reads.counts}
                               if reads is not None else {}),
                        }, ensure_ascii=False))
                return process.wait()
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    operation = sys.argv[1:]
    if operation == ["verify"]:
        try:
            result = bridge({"operation": "verify"}, timeout=60)
        except (OSError, ValueError) as error:
            sys.exit(str(error))
        print(result["output"])
        sys.exit(result["code"])
    if operation == ["delegate_qwen"]:
        try:
            timeout = int(os.environ["GAMMA_PI_WORKER_TIMEOUT"])
            payload = json.load(sys.stdin)
            result = bridge({"operation": "delegate_qwen", "id": payload["id"],
                             "instruction": payload["instruction"]}, timeout=timeout)
        except (KeyError, OSError, TypeError, ValueError) as error:
            sys.exit(str(error))
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(0)
    sys.exit(run(json.load(sys.stdin)))
