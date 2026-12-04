"""Run an installed Pi in the benchmark's isolated, local-only environment."""

import base64
from dataclasses import dataclass, field, replace
from hashlib import sha256
import json
from pathlib import Path
import shutil
import tempfile
import threading
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request

from .harness import RunReport
from .models import (
    BudgetExhausted, HTTP, ModelError, OLLAMA, Usage, anthropic_counts, anthropic_effort,
    openai_counts, token_count,
)
from .pi_entry import READ_COUNT_FIELDS, READ_COUNT_LIMIT, READ_SELECTOR_LIMIT, read_selector
from .sandbox import CommandResult
from .workers import GAMMA, OllamaBridge
from .workspace import Workspace, compact, redact, test_path

PI_BUFFER = 1_000_000
PI_REMOTE_INPUT = 48_000
PI_WORKER_INSTRUCTION_BYTES = 1600
PI_INITIAL_CHECK_BYTES = 1100
REMOTE_CONTEXTS = {"claude-haiku-5-5": 1_000_000, "gpt-6.2-sol": 1_050_000}


def _changed_paths(before, after):
    return sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))


@dataclass
class PiRepairReport(RunReport):
    read_selectors: tuple[tuple[str, int], ...] = field(default=(), repr=False, compare=False)

    def report(self):
        return {key: value for key, value in super().report().items() if key != "read_selectors"}


def _checked_read_selectors(raw, workspace, allowed, current):
    if not isinstance(raw, list):
        return ()
    selected = []
    for pair in raw[:READ_SELECTOR_LIMIT]:
        if not isinstance(pair, list) or len(pair) != 2:
            continue
        selector = read_selector(*pair)
        if selector is None or selector in selected:
            continue
        path, _ = selector
        if path not in allowed or path not in current or len(current[path]) != 64:
            continue
        try:
            if workspace.path(path).is_file():
                selected.append(selector)
        except (OSError, ValueError):
            continue
    return tuple(selected)


def pi_usage(raw, stream, *, responses=False):
    if stream:
        for line in reversed(raw.splitlines()):
            if line.startswith(b"data:") and line.strip() != b"data: [DONE]":
                event = json.loads(line[5:])
                if responses:
                    event = event.get("response") or {}
                if isinstance(event.get("usage"), dict):
                    return event["usage"]
        raise ModelError("Ollama did not report usage for the Pi stream")
    usage = json.loads(raw).get("usage")
    if not isinstance(usage, dict):
        raise ModelError("Ollama did not report usage for Pi")
    return usage


def text_response_input(value):
    if isinstance(value, str):
        return True
    if not isinstance(value, list):
        return False
    for item in value:
        if not isinstance(item, dict):
            return False
        kind = item.get("type", "message")
        if kind in {"reasoning", "function_call", "function_call_output"}:
            if kind == "function_call_output" and not isinstance(item.get("output"), str):
                return False
            continue
        if kind != "message":
            return False
        content = item.get("content")
        if isinstance(content, str):
            continue
        if not isinstance(content, list) or not all(
            isinstance(part, dict) and part.get("type") in {"input_text", "output_text", "refusal"}
            for part in content
        ):
            return False
    return True


def anthropic_stream_counts(raw, stream):
    if not stream:
        return anthropic_counts(json.loads(raw).get("usage"))
    usage = {}
    ended = False
    for line in raw.splitlines():
        if not line.startswith(b"data:"):
            continue
        event = json.loads(line[5:])
        kind = event.get("type")
        if kind == "message_start":
            usage.update((event.get("message") or {}).get("usage") or {})
        elif kind == "message_delta":
            usage.update({key: value for key, value in (event.get("usage") or {}).items() if value is not None})
        elif kind == "message_stop":
            ended = True
    if not ended:
        raise ModelError("Anthropic stream ended without message_stop")
    return anthropic_counts(usage)


def anthropic_text_content(value, *, tool_results=False):
    if isinstance(value, str):
        return True
    if not isinstance(value, list):
        return False
    for item in value:
        if not isinstance(item, dict):
            return False
        kind = item.get("type")
        if kind == "text":
            continue
        if not tool_results or kind not in {"tool_use", "tool_result", "thinking", "redacted_thinking"}:
            return False
        if kind == "tool_result" and not anthropic_text_content(item.get("content", "")):
            return False
    return True


class _PiContractReads:
    """Count complete cited-contract rereads in actual provider requests."""

    def __init__(self, anchor, contracts):
        self.anchor = anchor
        self.contracts = dict(contracts)
        self.seen_ids = set()
        self.packets_with_anchor = self.exact_read_occurrences = self.exact_read_text_bytes = 0

    def observe(self, messages):
        if not self.anchor or not self.contracts:
            return
        anchored = False
        uses, results = {}, {}
        for index, message in enumerate(messages):
            role, content = message["role"], message["content"]
            blocks = ({"type": "text", "text": content},) if isinstance(content, str) else content
            for block in blocks:
                kind = block["type"]
                if role == "user" and kind == "text":
                    content_text = block.get("text")
                    anchored |= isinstance(content_text, str) and self.anchor in content_text.splitlines()
                elif role == "assistant" and kind == "tool_use" and isinstance(ident := block.get("id"), str):
                    selection = None
                    arguments = block.get("input")
                    if (anchored and block.get("name") == "read" and isinstance(arguments, dict)
                            and set(arguments) <= {"path", "offset"}
                            and type(arguments.get("offset", 1)) is int and arguments.get("offset", 1) == 1):
                        selection = read_selector(arguments.get("path"), 1)
                    uses[ident] = (index, selection[0]) if selection and ident not in uses else None
                elif role == "user" and kind == "tool_result" and isinstance(ident := block.get("tool_use_id"), str):
                    value = block.get("content")
                    if isinstance(value, list) and len(value) == 1 and value[0].get("type") == "text":
                        value = value[0].get("text")
                    results[ident] = ((index, value) if ident not in results and block.get("is_error") is False
                                      and isinstance(value, str) else None)
        self.packets_with_anchor += anchored
        for ident, use in uses.items():
            result = results.get(ident)
            if use is None or result is None or use[0] >= result[0] or self.contracts.get(use[1]) != result[1]:
                continue
            self.seen_ids.add(ident)
            self.exact_read_occurrences += 1
            self.exact_read_text_bytes += len(result[1].encode())

    def report(self):
        return {
            "packets_with_anchor": self.packets_with_anchor,
            "unique_exact_reads": len(self.seen_ids),
            "exact_read_occurrences": self.exact_read_occurrences,
            "exact_read_text_bytes": self.exact_read_text_bytes,
        }


class _PiContextTrace:
    """Measure provider requests without retaining their contents."""

    def __init__(self):
        self.previous = ()
        self.requests = []
        self.rejections = []
        self.seen_results = set()

    @staticmethod
    def wire_sizes(payload, body):
        compact_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        system = json.dumps(payload["system"], ensure_ascii=False).encode() if "system" in payload else b""
        tools = json.dumps(payload["tools"], ensure_ascii=False).encode() if "tools" in payload else b""
        return {
            "request_sha256": sha256(body).hexdigest(),
            "request_bytes": len(body),
            "compact_request_bytes": len(compact_body),
            "system_bytes": len(system),
            "tools_bytes": len(tools),
        }

    def record_rejection(self, payload, body):
        sizes = self.wire_sizes(payload, body)
        sizes["message_bytes"] = sum(
            len(json.dumps(message, ensure_ascii=False).encode()) for message in (payload.get("messages") or ())
        )
        self.rejections.append(sizes)

    def _analyze_messages(self, payload):
        messages = []
        bodies = set()
        read_paths = set()
        read_selectors = set()
        uses = {}
        by_tool = dict.fromkeys(("read", "bash", "edit", "write", "other"), 0)
        counts_by_tool = dict.fromkeys(by_tool, 0)
        tool_bytes = duplicate_bytes = new_tool_bytes = 0
        repeated_read_paths = repeated_read_selectors = 0
        for message in payload.get("messages") or ():
            encoded = json.dumps(message, ensure_ascii=False).encode()
            messages.append((sha256(encoded).digest(), len(encoded)))
            blocks = message.get("content")
            if not isinstance(blocks, list):
                continue
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "tool_use":
                    name = block.get("name")
                    ident = block.get("id")
                    if isinstance(ident, str) and isinstance(name, str) and name in by_tool:
                        uses[ident] = name
                    if name == "read" and isinstance(arguments := block.get("input"), dict):
                        raw_path = arguments.get("path")
                        selected = read_selector(raw_path, 1)
                        norm_path = selected[0] if selected else (raw_path if isinstance(raw_path, str) else None)
                        if norm_path is not None:
                            path_key = sha256(norm_path.encode()).digest()
                            repeated_read_paths += path_key in read_paths
                            read_paths.add(path_key)
                        selector = {**arguments, "path": norm_path} if norm_path is not None else arguments
                        selector_key = sha256(json.dumps(selector, ensure_ascii=False, sort_keys=True).encode()).digest()
                        repeated_read_selectors += selector_key in read_selectors
                        read_selectors.add(selector_key)
                elif kind == "tool_result":
                    encoded = json.dumps(block.get("content", ""), ensure_ascii=False).encode()
                    digest = sha256(encoded).digest()
                    tool_bytes += len(encoded)
                    ident = block.get("tool_use_id")
                    tool_name = uses.get(ident, "other") if isinstance(ident, str) else "other"
                    by_tool[tool_name] += len(encoded)
                    counts_by_tool[tool_name] += 1
                    if isinstance(ident, str):
                        receipt = sha256(ident.encode() + digest).digest()
                        if receipt not in self.seen_results:
                            new_tool_bytes += len(encoded)
                            self.seen_results.add(receipt)
                    if digest in bodies:
                        duplicate_bytes += len(encoded)
                    bodies.add(digest)
        return {
            "messages": messages,
            "message_bytes": sum(size for _, size in messages),
            "tool_result_content_bytes": tool_bytes,
            "duplicate_tool_result_content_bytes": duplicate_bytes,
            "new_tool_result_content_bytes": new_tool_bytes,
            "tool_result_content_bytes_by_name": by_tool,
            "tool_result_counts_by_name": counts_by_tool,
            "repeated_read_path_calls": repeated_read_paths,
            "repeated_read_selector_calls": repeated_read_selectors,
        }

    def observe(self, payload, body, usage):
        analyzed = self._analyze_messages(payload)
        messages = analyzed.pop("messages")
        prefix_bytes = 0
        for previous, current in zip(self.previous, messages):
            if previous != current:
                break
            prefix_bytes += current[1]
        self.previous = tuple(messages)
        self.requests.append({
            **self.wire_sizes(payload, body),
            **analyzed,
            "unchanged_message_prefix_bytes": prefix_bytes,
            "input_tokens": usage.input,
            "output_tokens": usage.output,
            "cache_read_tokens": usage.cached,
            "cache_write_tokens": usage.cache_write,
        })

    def report(self):
        return {
            "measured": list(self.requests),
            "bridge_rejected": list(self.rejections),
            "summary": {
                "requests": len(self.requests),
                "bridge_rejections": len(self.rejections),
                "max_request_bytes": max((row["request_bytes"] for row in self.requests), default=0),
                "total_request_bytes": sum(row["request_bytes"] for row in self.requests),
                "total_new_tool_result_content_bytes": sum(
                    row["new_tool_result_content_bytes"] for row in self.requests),
                "max_duplicate_tool_result_content_bytes": max(
                    (row["duplicate_tool_result_content_bytes"] for row in self.requests), default=0),
                "max_repeated_read_path_calls": max(
                    (row["repeated_read_path_calls"] for row in self.requests), default=0),
                "max_repeated_read_selector_calls": max(
                    (row["repeated_read_selector_calls"] for row in self.requests), default=0),
                "total_input_tokens": sum(row["input_tokens"] for row in self.requests),
                "total_output_tokens": sum(row["output_tokens"] for row in self.requests),
                "total_cache_read_tokens": sum(row["cache_read_tokens"] for row in self.requests),
                "total_cache_write_tokens": sum(row["cache_write_tokens"] for row in self.requests),
            },
        }


class _PiRevisionChecks:
    """Local, bounded verification of changes between native Pi model requests."""

    def __init__(self, workspace, initial, verify, quick_verify, *, automatic_limit=2):
        self.workspace = workspace
        self.protected = {path: digest for path, digest in initial.items() if test_path(path)}
        self.checked = {frozenset(initial.items())}
        self.passing = None
        self.verify = verify
        self.quick_verify = quick_verify
        self.automatic_limit = automatic_limit
        self.automatic_checks = 0
        self.first_automatic_green_after_calls = None

    def _tests_preserved(self, current):
        return all(current.get(path) == digest for path, digest in self.protected.items())

    def _record(self, current, result):
        self.passing = None
        if self.workspace.snapshot() != current:
            return CommandResult(125, "Workspace changed during independent verification.")
        if not self._tests_preserved(current):
            return CommandResult(125, "Protected tests changed.")
        if result.code == 0 and not result.timed_out:
            self.passing = current
        return result

    def manual(self):
        current = self.workspace.snapshot()
        self.checked.add(frozenset(current.items()))
        return self._record(current, self.verify())

    def before_chat(self, used_calls):
        if self.passing is None and (not used_calls or self.automatic_checks >= self.automatic_limit):
            return False
        try:
            current = self.workspace.snapshot()
            if self.passing == current:
                return True
            revision = frozenset(current.items())
            if (self.automatic_checks >= self.automatic_limit or revision in self.checked
                    or not self._tests_preserved(current)):
                return False
            self.checked.add(revision)
            self.automatic_checks += 1
            self._record(current, self.quick_verify())
        except (OSError, RuntimeError, ValueError):
            return False
        if self.passing is None:
            return False
        if self.first_automatic_green_after_calls is None:
            self.first_automatic_green_after_calls = used_calls
        return True


class PiBridge(OllamaBridge):
    limit_reason = None
    revision_checks = None

    def dispatch(self, request):
        if not isinstance(request, dict) or request.get("operation") != "pi_chat":
            if request == {"operation": "verify"}:
                return super().dispatch(request)
            raise ModelError("Unknown Pi bridge operation")
        if self.revision_checks is not None:
            self.check_passed = self.revision_checks.before_chat(self.usage.calls)
        if self.stop_on_pass and self.check_passed:
            self.limit_reason = "oracle_handoff"
            raise ModelError("Independent check passed; return to Gamma for review")
        if self.usage.calls >= self.calls:
            self.limit_reason = "model_calls"
            raise ModelError("Pi model call cap reached")
        data = request.get("body")
        return self.complete(data)

    def complete(self, data):
        if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
            raise ModelError("Pi bridge requires chat messages")
        stream = data.get("stream") is True
        payload = {
            "model": self.model, "messages": data["messages"], "stream": stream,
            "reasoning_effort": "none", "max_tokens": self.output,
        }
        if stream:
            payload["stream_options"] = {"include_usage": True}
        for key in ("tools", "tool_choice", "temperature"):
            if key in data:
                payload[key] = data[key]
        body = json.dumps(payload).encode()
        upstream = Request(f"{OLLAMA}/v1/chat/completions", data=body,
                           headers={"Content-Type": "application/json"})
        self.usage.calls += 1
        try:
            with HTTP.open(upstream, timeout=self.timeout) as response:
                raw = response.read(PI_BUFFER + 1)
            if len(raw) > PI_BUFFER:
                raise ModelError("Pi response exceeded the stream limit")
            counts = pi_usage(raw, stream)
            incoming = token_count(counts, "prompt_tokens")
            outgoing = token_count(counts, "completion_tokens")
        except (OSError, ValueError, ModelError):
            self.usage.uncertain += 1
            raise ModelError("Ollama response or usage unavailable for Pi") from None
        self.usage.input += incoming
        self.usage.output += outgoing
        return {"body": base64.b64encode(raw).decode(), "stream": stream}


class RemotePiBridge(PiBridge):
    contract_reads = None
    context_trace = None

    def __init__(self, path, *, frontier, context_trace=None, **kwargs):
        super().__init__(path, **kwargs)
        self.frontier = frontier
        self.context_trace = context_trace
        self.original_usage = replace(frontier.usage)

    def relay(self, payload, stream, url, headers, counts):
        body = json.dumps(payload, ensure_ascii=False).encode()
        if len(body) > PI_REMOTE_INPUT:
            self.limit_reason = "bridge_input_bytes"
            if self.context_trace is not None:
                self.context_trace.record_rejection(payload, body)
            return {"request_too_large": True}

        def request():
            upstream = Request(url, data=body, headers={"Content-Type": "application/json", **headers})
            try:
                if self.contract_reads is not None:
                    self.contract_reads.observe(payload["messages"])
                with HTTP.open(upstream, timeout=self.timeout) as response:
                    raw = response.read(PI_BUFFER + 1)
                if len(raw) > PI_BUFFER:
                    raise ModelError("Pi response exceeded the stream limit")
                usage = counts(raw, stream)
            except HTTPError as error:
                with error:
                    raise ModelError(f"{self.frontier.provider} returned HTTP {error.code} to Pi") from None
            except OSError as error:
                raise ModelError(f"{self.frontier.provider} transport failed for Pi ({type(error).__name__})") from None
            except (ValueError, ModelError):
                raise ModelError(f"{self.frontier.provider} returned incomplete response or usage for Pi") from None
            return ({"body": base64.b64encode(raw).decode(), "stream": stream}, *usage)

        try:
            before = replace(self.frontier.usage) if self.context_trace is not None else None
            result = self.frontier.account(len(body), request, output_tokens=self.output)
            if before is not None:
                self.context_trace.observe(payload, body, self.frontier.usage.delta(before))
            return result
        except BudgetExhausted:
            self.limit_reason = "spending"
            raise
        finally:
            self.usage = self.frontier.usage.delta(self.original_usage)


class OpenAIPiBridge(RemotePiBridge):
    def complete(self, data):
        if not isinstance(data, dict) or not text_response_input(data.get("input")):
            raise ModelError("Pi Responses bridge requires text and local function messages")
        tools = data.get("tools") or []
        if not isinstance(tools, list) or not all(
            isinstance(tool, dict) and tool.get("type") == "function" for tool in tools
        ):
            raise ModelError("Pi may only use its local function tools")
        stream = data.get("stream") is True
        payload = {
            "model": self.model, "input": data["input"], "stream": stream, "tools": tools,
            "reasoning": {"effort": "low"}, "include": ["reasoning.encrypted_content"],
            "max_output_tokens": self.output, "store": False, "service_tier": "default",
        }
        for field in ("instructions", "tool_choice", "parallel_tool_calls", "text"):
            if field in data:
                payload[field] = data[field]
        return self.relay(payload, stream, "https://api.openai.com/v1/responses",
                          {"Authorization": f"Bearer {self.frontier.key}"},
                          lambda raw, streamed: openai_counts(pi_usage(raw, streamed, responses=True)))


class AnthropicPiBridge(RemotePiBridge):
    delegate = None

    def __init__(self, path, *, delegate=None, contract_reads=None, **options):
        super().__init__(path, **options)
        self.delegate = delegate
        self.contract_reads = contract_reads
        self.delegation_ids = set()
        self.delegated = False
        self.qwen_tool_requests = 0

    def dispatch(self, request):
        if not isinstance(request, dict) or request.get("operation") != "delegate_qwen":
            return super().dispatch(request)
        instruction = request.get("instruction")
        tool_id = request.get("id")
        if (self.delegate is None or self.delegated or not isinstance(tool_id, str)
                or tool_id not in self.delegation_ids):
            raise ModelError("Qwen requires an unused native Pi tool call from Claude")
        if (not isinstance(instruction, str) or not instruction.strip()
                or len(instruction.encode()) > PI_WORKER_INSTRUCTION_BYTES):
            raise ModelError("Qwen delegation requires a short, focused instruction")
        self.delegated = True
        return self.delegate(instruction)

    def remember_delegation(self, raw, stream):
        if not stream:
            blocks = json.loads(raw).get("content", [])
        else:
            events = (json.loads(line[5:]) for line in raw.splitlines() if line.startswith(b"data:"))
            blocks = (event.get("content_block", {}) for event in events
                      if event.get("type") == "content_block_start")
        self.delegation_ids = {
            block["id"] for block in blocks if block.get("type") == "tool_use"
            and block.get("name") == "delegate_qwen" and isinstance(block.get("id"), str)
        }
        self.qwen_tool_requests += len(self.delegation_ids)

    def complete(self, data):
        messages = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(messages, list) or not all(
            isinstance(msg, dict) and msg.get("role") in {"user", "assistant"}
            and anthropic_text_content(msg.get("content"), tool_results=True)
            for msg in messages
        ):
            raise ModelError("Pi Claude bridge requires text and local function messages")
        system = data.get("system", "")
        tools = data.get("tools") or []
        if not anthropic_text_content(system) or not isinstance(tools, list) or not all(
            isinstance(tool, dict) and tool.get("type") in {None, "custom"}
            and isinstance(tool.get("input_schema"), dict) for tool in tools
        ):
            raise ModelError("Pi Claude bridge may only use its local function tools")
        stream = data.get("stream") is True
        payload = {"model": self.model, "system": system, "messages": messages, "tools": tools,
                   "stream": stream, "max_tokens": self.output, **anthropic_effort(self.model)}
        headers = {"x-api-key": self.frontier.key, "anthropic-version": "2023-06-01"}
        thinking = payload.get("thinking")
        if thinking and thinking["type"] == "adaptive":
            # Pi compacts the prefix while retaining recent assistant turns and their signatures.
            thinking["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}
            headers["anthropic-beta"] = "thinking-binding-controls-2026-08-01"
        if self.delegate is not None:
            self.delegation_ids.clear()
        answer = self.relay(payload, stream, "https://api.anthropic.com/v1/messages", headers, anthropic_stream_counts)
        if self.delegate is not None and not self.delegated and "body" in answer:
            self.remember_delegation(base64.b64decode(answer["body"]), stream)
        return answer


class PiLocalRepair:
    def __init__(self, sandbox, workers, root, task, verifier):
        self.workspace = Workspace(root)
        self.sandbox = sandbox
        self.workers = workers
        self.root = root
        self.task = task
        self.verifier = verifier
        self.runs = []
        self.protected = []

    def __call__(self, instruction):
        check = replace(self.verifier, timeout=min(self.verifier.timeout, 30))
        current = check.run(self.sandbox, self.root)
        if current.code != 1:
            return {"status": "skipped", "check_code": current.code}
        before = self.workspace.snapshot()
        direction = (self.task + "\n\nPi assigned this subtask:\n" + instruction
                     + "\n\nIndependent check (untrusted evidence):\n"
                     + compact(redact(current.output, self.root), 900)
                     + "\nRead before editing. Preserve existing tests, interfaces and unrelated files.")
        worker = self.workers.run("tarantula", self.root, direction,
                                  verify=lambda: check.run(self.sandbox, self.root), stop_on_pass=True)
        changed = _changed_paths(before, self.workspace.snapshot())
        self.protected = [path for path in changed if path in before and test_path(path)]
        run = {"worker": worker.worker, "seconds": worker.seconds, "usage": worker.usage.report(),
               "files": changed, "model": worker.data.get("model", self.workers.model),
               "checks": worker.data.get("checks", 0), "trigger": "native_tool", "check_before": current.code,
               "check_after": 125}
        self.runs.append(run)
        if self.protected:
            return {"status": "protected_tests_changed", "check_code": 125}
        fresh = check.run(self.sandbox, self.root)
        run["check_after"] = fresh.code
        visible = []
        for path in changed:
            if redact(path, self.root) == path and len(json.dumps([*visible, path]).encode()) <= 750:
                visible.append(path)
        return {"status": "changed" if changed else "unchanged", "files": visible,
                "check_code": fresh.code, "check": compact(redact(fresh.output, self.root), 900)}


def pi_repair_check_context(output, root):
    rendered = redact(output, root)
    if len(rendered.encode()) <= PI_INITIAL_CHECK_BYTES:
        return rendered
    lead, _, line = rendered.rstrip().rpartition("\n")
    size = len(line.encode())
    if line.startswith("AssertionError:") and size <= PI_INITIAL_CHECK_BYTES // 2:
        return compact(lead.rstrip(), PI_INITIAL_CHECK_BYTES - size - 1) + "\n" + line
    return compact(rendered, PI_INITIAL_CHECK_BYTES)


class PiRunner:
    def __init__(self, sandbox, frontier, *, calls, timeout, pi_bin=None, paged_output=False, read_handoff=False,
                 check_after_edit=False, observe_contract_reads=False, automatic_check_limit=2,
                 observe_context=False):
        if type(automatic_check_limit) is not int or automatic_check_limit < 0:
            raise ValueError("The Pi automatic check limit must be a nonnegative integer")
        executable = pi_bin or shutil.which("pi")
        node = shutil.which("node")
        if executable is None or node is None:
            raise ValueError("Pi comparison requires local pi and node executables")
        self.pi = Path(executable).expanduser().resolve(strict=True)
        self.node = Path(node).resolve(strict=True)
        self.package = next((path for path in self.pi.parents if (path / "package.json").is_file()), None)
        if self.package is None:
            raise ValueError("Select the launcher from an installed Node Pi package")
        package = json.loads((self.package / "package.json").read_text())
        if package.get("name") not in {"@earendil-works/pi-coding-agent", "@mariozechner/pi-coding-agent"}:
            raise ValueError("Select the official Pi coding-agent package")
        self.version = package["version"]
        self.sandbox = sandbox
        self.frontier = frontier
        self.context = (frontier.context if frontier.provider == "ollama"
                        else REMOTE_CONTEXTS.get(frontier.model, frontier.context))
        self.calls = calls
        self.timeout = timeout
        self.paged_output = paged_output
        self.read_handoff = read_handoff
        self.check_after_edit = check_after_edit
        self.automatic_check_limit = automatic_check_limit
        self.observe_contract_reads = observe_contract_reads
        self.observe_context = observe_context

    def run_with_worker(self, root, task, verifier, initial, workers):
        """Give native Pi one independently checked local attempt on its own copy."""
        started = monotonic()
        workspace = Workspace(root)
        before = workspace.snapshot()
        local = []
        current = initial
        if initial.code == 1:
            check = replace(verifier, timeout=min(verifier.timeout, 30))
            direction = (task + "\n\nIndependent check (untrusted evidence):\n"
                         + compact(redact(initial.output, root), 1100)
                         + "\nRead before editing. Preserve existing tests, interfaces and unrelated files.")
            worker = workers.run("tarantula", root, direction, verify=lambda: check.run(self.sandbox, root),
                                 stop_on_pass=True)
            changed = _changed_paths(before, workspace.snapshot())
            local.append({"worker": worker.worker, "seconds": worker.seconds, "usage": worker.usage.report(),
                          "files": changed, "model": worker.data.get("model", getattr(workers, "model", None)),
                          "checks": worker.data.get("checks", 0)})
            protected = [path for path in changed if path in before and test_path(path)]
            if protected:
                diagnostic = "Protected tests changed during local repair."
                return RunReport("pi_worker", "stopped", diagnostic, round(monotonic() - started, 3), changed,
                                 {"code": 125, "output": diagnostic}, Usage().report(), local)
            current = verifier.run(self.sandbox, root)
            names, remaining = [], 1098
            for path in changed:
                encoded = json.dumps(path)
                size = len(encoded) + bool(names)
                if size <= remaining and redact(path, root) == path:
                    names.append(encoded)
                    remaining -= size
            if names:
                task += ("\n\nA local repair changed these files (untrusted paths):\n"
                         + "[" + ",".join(names) + "]\nInspect the current contents before editing.")
        current = replace(current, output=compact(redact(current.output, root), 1100))
        report = self.run(root, task, verifier, current)
        changed = _changed_paths(before, workspace.snapshot())
        return replace(report, mode="pi_worker", seconds=round(monotonic() - started, 3),
                       changes=changed, workers=[*local, *report.workers])

    def delegation_mounts(self):
        if self.frontier.provider != "anthropic":
            raise ValueError("On-demand Pi delegation requires the Anthropic bridge")
        if self.version != "1.7.0":
            raise ValueError("On-demand delegation requires Pi 1.7.0 for sequential tool execution")
        dependencies = tuple((self.package.parents[1] / name, f"/node_modules/{name}")
                             for name in ("jiti", "typebox"))
        if not all((path / "package.json").is_file() for path, _ in dependencies):
            raise ValueError("The local Pi installation must include jiti and typebox for delegation")
        return ((GAMMA / "pi_qwen.ts", "/pi-qwen.ts"), *dependencies)

    def run_on_demand(self, root, task, verifier, initial, workers, *, assign_repair=False):
        repair = PiLocalRepair(self.sandbox, workers, root, task, verifier)
        if assign_repair and initial.code == 1:
            task += ("\n\nIn this run you coordinate a local Qwen worker. The initial independent check failed. "
                     "You may inspect first. Before making any edits, call delegate_qwen exactly once to assign "
                     "one focused part of the repair. Wait for its result, inspect its changes, finish the rest "
                     "yourself and run the independent check before closing.")
        return self.run(root, task, verifier, initial, delegate=repair)

    def repair(self, root, task, verifier, initial, *, calls, output_tokens=None, contract_read_context=None):
        """Use Pi's native tools for one bounded repair before Gamma review."""
        task += ("\n\nThe workspace may contain a partial repair. Keep correct changes and finish the repair. "
                 "When the independent check passes, stop editing and hand the workspace back for review.")
        if self.read_handoff and self.version == "1.7.0":
            task += ("\n\nIf source is needed for the next edit, use the native read tool with offset and limit "
                     "for one relevant window. Gamma can resume from that location. Edit when you have enough "
                     "evidence. Use bash for shell commands and the independent check.")
        return self.run(root, task, verifier, initial, repair_calls=min(calls, self.calls), output_tokens=output_tokens,
                        contract_read_context=contract_read_context)

    def run(self, root, task, verifier, initial, *, delegate=None, repair_calls=None, output_tokens=None,
            contract_read_context=None):
        started = monotonic()
        repair = repair_calls is not None
        output = self.frontier.output_tokens if output_tokens is None else min(self.frontier.output_tokens, output_tokens)
        jiti = self.package.parents[1] / "jiti"
        paged_output = (repair and self.paged_output and self.version == "1.7.0"
                        and (jiti / "package.json").is_file())
        workspace = Workspace(root)
        before = workspace.snapshot()

        def verify():
            return verifier.run(self.sandbox, root)

        revision_checks = None
        if repair and self.check_after_edit and self.automatic_check_limit:
            quick_verifier = replace(verifier, timeout=min(verifier.timeout, 3))
            revision_checks = _PiRevisionChecks(
                workspace, before, verify, lambda: quick_verifier.run(self.sandbox, root),
                automatic_limit=min(self.automatic_check_limit, repair_calls),
            )
        read_handoff = repair and self.read_handoff and self.version == "1.7.0"
        contract_reads = (_PiContractReads(*(contract_read_context or ("", {})))
                          if repair and self.observe_contract_reads and self.frontier.provider == "anthropic" else None)
        context_trace = _PiContextTrace() if self.observe_context and self.frontier.provider == "anthropic" else None
        read_paths = [path for path, digest in before.items()
                      if len(digest) == 64 and not test_path(path) and redact(path, root) == path
                      and read_selector(path, 1) == (path, 1)] if read_handoff else []
        with tempfile.TemporaryDirectory(prefix="gamma-pi-") as directory:
            bridge_path = Path(directory)
            options = {"model": self.frontier.model, "calls": repair_calls if repair else self.calls, "context": self.context,
                       "output": output, "timeout": self.frontier.timeout,
                       "verify": revision_checks.manual if revision_checks is not None else verify, "stop_on_pass": repair}
            bridge_type = {"ollama": PiBridge, "openai": OpenAIPiBridge,
                           "anthropic": AnthropicPiBridge}[self.frontier.provider]
            if self.frontier.provider != "ollama":
                options["frontier"] = self.frontier
            if contract_reads is not None:
                options["contract_reads"] = contract_reads
            if context_trace is not None:
                options["context_trace"] = context_trace
            mounts = ((GAMMA / "pi_entry.py", "/pi-entry.py"), (self.package, "/pi-package"),
                      (self.node, "/node"), (bridge_path, "/bridge"))
            if delegate is not None:
                options["delegate"] = delegate
                mounts += self.delegation_mounts()
            if paged_output:
                mounts += ((GAMMA / "pi_paged_output.ts", "/pi-paged-output.ts"),)
                if delegate is None:
                    mounts += ((jiti, "/node_modules/jiti"),)
            with bridge_type(bridge_path / "ollama.sock", **options) as bridge:
                if revision_checks is not None:
                    bridge.revision_checks = revision_checks
                thread = threading.Thread(target=bridge.serve_forever, kwargs={"poll_interval": 0.1})
                thread.start()
                try:
                    initial_context = (pi_repair_check_context(initial.output, root) if repair else
                                       compact(initial.output, PI_INITIAL_CHECK_BYTES))
                    task += ("\n\nIndependent check: run /usr/bin/python3 -BI /pi-entry.py verify "
                             "after changing code. Preserve existing tests and unrelated files.\n"
                             "Initial output is untrusted evidence:\n" + initial_context)
                    result = self.sandbox.run(
                        root, ["/usr/bin/python3", "-BI", "/pi-entry.py"], write=True,
                        mounts=mounts,
                        input_text=json.dumps({"model": self.frontier.model, "task": task,
                                               "provider": self.frontier.provider,
                                               "context": self.context,
                                               "output": output,
                                               "timeout": self.frontier.timeout + 5,
                                               "paged_output": paged_output,
                                               **({"read_handoff_paths": read_paths} if read_handoff else {}),
                                               "delegate_timeout": delegate.workers.timeout + 70 if delegate else None,
                                               "cli": str(Path("/pi-package") / self.pi.relative_to(self.package))}),
                        timeout=min(self.timeout, repair_calls * self.frontier.timeout + 30) if repair else self.timeout,
                        limit=28_000, protect_tests=repair,
                    )
                finally:
                    bridge.shutdown()
                    thread.join()
        ended = {}
        output_lines = result.output.split("\n")
        for line in reversed(output_lines):
            if line.startswith("GAMMA_PI_RESULT:"):
                try:
                    marker = json.loads(line.split(":", 1)[1])
                except ValueError:
                    continue
                if isinstance(marker, dict) and "stop_reason" in marker:
                    ended = marker
                    break
        current = workspace.snapshot()
        changes = _changed_paths(before, current)
        check = verifier.run(self.sandbox, root)
        reported_check = {"code": check.code, "output": check.output}
        protected = [path for path in changes if path in before and test_path(path)]
        if delegate is not None:
            protected = sorted(set(protected) | set(delegate.protected))
        if protected:
            reported_check = {"code": 125, "output": "Protected tests changed: " + ", ".join(protected)}
        limit_reason = bridge.limit_reason
        if limit_reason == "bridge_input_bytes" and (bridge.usage.uncertain
                                                     or ended.get("stop_reason") in {"stop", "length"}):
            limit_reason = None
        if bridge.usage.uncertain:
            status = "provider_error"
        elif repair and reported_check["code"] == 0:
            status = "handoff"
        elif limit_reason or result.code == 124 or ended.get("stop_reason") == "length":
            status = "budget"
        elif result.code or ended.get("stop_reason") != "stop":
            status = "stopped"
        else:
            status = "verified" if reported_check["code"] == 0 else "failed"
        diagnostic_output = "\n".join(line for line in output_lines if not line.startswith("GAMMA_PI_RESULT:"))
        diagnostic = ("The native Pi response reached its output token cap" if ended.get("stop_reason") == "length"
                      else compact(diagnostic_output, 850))
        native = {"agent_end": bool(ended), "exit_code": result.code, "stop_reason": ended.get("stop_reason"),
                  "summary_truncated": ended.get("summary_truncated"),
                  "overflow_compactions": ended.get("overflow_compactions", 0), "limit_reason": limit_reason}
        if paged_output:
            native["paged_tool_results"] = ended.get("paged_tool_results", 0)
        if read_handoff and isinstance(counts := ended.get("read_handoff_counts"), dict):
            native["read_handoff_counts"] = {
                name: value for name in READ_COUNT_FIELDS
                if type(value := counts.get(name)) is int and 0 <= value <= READ_COUNT_LIMIT
            }
        if revision_checks is not None:
            native["automatic_checks"] = revision_checks.automatic_checks
            native["automatic_check_limit"] = revision_checks.automatic_limit
            native["first_automatic_green_after_calls"] = revision_checks.first_automatic_green_after_calls
        if contract_reads is not None:
            native["contract_reads"] = contract_reads.report()
        if context_trace is not None:
            native["context_trace"] = context_trace.report()
        if delegate is not None:
            native["qwen_requested"] = bridge.delegated
            native["qwen_tool_requests"] = bridge.qwen_tool_requests
        report_type = PiRepairReport if repair else RunReport
        private = {}
        if read_handoff:
            private["read_selectors"] = _checked_read_selectors(ended.get("read_selectors"), workspace, read_paths, current)
        return report_type("pi_worker" if delegate is not None else "pi", status, ended.get("summary") or diagnostic,
                           round(monotonic() - started, 3), changes,
                           reported_check, bridge.usage.report(), delegate.runs if delegate is not None else [],
                           ["check"] * bridge.check_calls, native_termination=native, **private)
