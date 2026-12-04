"""Unified LLM provider layer (Ollama local default, API via env/skm, and Mock)."""

from __future__ import annotations

import json
import os
import re
import socket
import time
import urllib.error
import urllib.request
import uuid
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from .config import ProviderConfig, SpiderConfig
from .pii import MODEL_NOTICE, PIIRedactor, is_local_url
from .tokens import estimate_tokens


class LLMProviderError(RuntimeError):
    """Raised when an LLM provider call fails or lacks credentials."""


@dataclass(slots=True)
class LLMToolCall:
    """Normalized tool call returned by any LLM provider."""

    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(slots=True)
class LLMResponse:
    """Normalized response returned by any LLM provider."""

    content: str = ""
    tool_calls: list[LLMToolCall] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    raw: dict[str, Any] = field(default_factory=dict)
    truncated: bool = False  # the provider stopped because of its output limit
    # Part of `tokens_in` that was read from / written to the provider's prompt cache (0 when unknown).
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    thinking_blocks: list[dict[str, Any]] = field(default_factory=list)


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_TOOL_CALL_TAG_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.IGNORECASE | re.DOTALL)


def strip_thinking_blocks(text: str) -> str:
    """Remove `<think>...</think>` reasoning blocks emitted by local reasoning models."""
    if not text:
        return ""
    cleaned = _THINK_BLOCK_RE.sub("", text)
    return cleaned.strip()


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract a JSON object from raw text, fenced blocks, or surrounding prose."""
    if not text:
        return None
    stripped = strip_thinking_blocks(text)
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    fence_m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, flags=re.DOTALL)
    if fence_m:
        try:
            parsed = json.loads(fence_m.group(1))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(stripped[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_RETRY_DELAYS_S: tuple[float, ...] = (0.5, 2.0)


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: int,
) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    attempts = len(_RETRY_DELAYS_S) + 1
    for attempt in range(attempts):
        last = attempt == attempts - 1
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:400]
            exc.close()
            if exc.code in _RETRY_STATUSES and not last:
                time.sleep(_RETRY_DELAYS_S[attempt])  # rate limit or overloaded server: worth one more try
                continue
            raise LLMProviderError(f"HTTP {exc.code} error calling {url}: {err_body}") from exc
        except urllib.error.URLError as exc:
            # A timeout may pass; a refused connection (server not running) will not heal in two seconds.
            if isinstance(exc.reason, (TimeoutError, socket.timeout)) and attempt == 0:
                continue
            raise LLMProviderError(f"Unable to connect to {url}: {exc.reason}") from exc
        except TimeoutError as exc:
            if attempt == 0:
                continue
            raise LLMProviderError(f"Timeout calling {url}") from exc
        except json.JSONDecodeError as exc:
            raise LLMProviderError(f"Invalid JSON response from {url}: {exc}") from exc
    raise LLMProviderError(f"No response from {url}")


def _require_api_key(provider_name: str, api_key_env: str) -> str:
    if not api_key_env:
        raise LLMProviderError(
            f"Provider '{provider_name}' has no `api_key_env` configured in .spider/config.toml."
        )
    key = os.environ.get(api_key_env, "").strip()
    if not key:
        raise LLMProviderError(
            f"Missing environment variable '{api_key_env}'. "
            f"Store it via `skm add {provider_name} {api_key_env}` and run with: "
            f"`skm run {provider_name} -- spider ...`"
        )
    return key


def _new_call_id(prefix: str) -> str:
    """Unique id for a tool call when the provider gives none (ids must never repeat across steps)."""
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _parse_args(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str) and raw_args.strip():
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return {}
    return {}


class LLMProvider(ABC):
    """Abstract base class for LLM providers."""

    name: str = "base"
    model: str = ""

    @abstractmethod
    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
        temperature: float = 0.1,
    ) -> LLMResponse:
        """Send chat messages and optional tool schemas to the LLM."""


def _extract_text_tool_calls(
    content: str,
    valid_tool_names: set[str],
) -> list[LLMToolCall]:
    """Fallback parser for local models that emit `<tool_call>` or JSON instead of native tool_calls."""
    if not content or not valid_tool_names:
        return []
    calls: list[LLMToolCall] = []
    for idx, match in enumerate(_TOOL_CALL_TAG_RE.finditer(content)):
        obj = extract_json_object(match.group(1))
        if obj and isinstance(obj.get("name"), str) and obj["name"].strip() in valid_tool_names:
            calls.append(
                LLMToolCall(
                    id=_new_call_id("ollama_text"),
                    name=obj["name"].strip(),
                    arguments=_parse_args(obj.get("arguments")),
                )
            )
    if calls:
        return calls

    obj = extract_json_object(content)
    if obj and isinstance(obj.get("name"), str) and obj["name"].strip() in valid_tool_names:
        calls.append(
            LLMToolCall(
                id=_new_call_id("ollama_json"),
                name=obj["name"].strip(),
                arguments=_parse_args(obj.get("arguments")),
            )
        )
    return calls


class OllamaProvider(LLMProvider):
    """Local Ollama `/api/chat` provider ($0 local execution)."""

    def __init__(self, config: ProviderConfig, name: str = "ollama") -> None:
        self.name = name
        self.config = config
        self.model = config.model
        self.base_url = config.base_url.rstrip("/")

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
        temperature: float = 0.1,
    ) -> LLMResponse:
        ollama_msgs: list[dict[str, Any]] = []
        for m in messages:
            role = m.get("role", "user")
            msg: dict[str, Any] = {"role": role, "content": m.get("content") or ""}
            if role == "tool" and m.get("name"):
                msg["tool_name"] = m["name"]
            if role == "assistant" and m.get("tool_calls"):
                msg["tool_calls"] = [
                    {
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": tc.get("arguments", {}),
                        },
                    }
                    for tc in m["tool_calls"]
                ]
            ollama_msgs.append(msg)

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": ollama_msgs,
            "stream": False,
            "think": self.config.think,
            "options": {"temperature": temperature},
        }
        if self.config.num_ctx > 0:
            payload["options"]["num_ctx"] = self.config.num_ctx
        if tools:
            payload["tools"] = tools
        if json_mode:
            payload["format"] = "json"

        data = _http_post_json(
            f"{self.base_url}/api/chat",
            payload,
            headers={},
            timeout=self.config.timeout_seconds,
        )
        message = data.get("message") or {}
        raw_content = str(message.get("content") or "")
        content = strip_thinking_blocks(raw_content)
        calls: list[LLMToolCall] = []
        for idx, tc in enumerate(message.get("tool_calls") or []):
            fn = tc.get("function") or {}
            calls.append(
                LLMToolCall(
                    id=str(tc.get("id") or _new_call_id("ollama")),
                    name=str(fn.get("name") or ""),
                    arguments=_parse_args(fn.get("arguments")),
                )
            )
        if not calls and tools and content:
            valid_names = {
                str(t.get("function", {}).get("name") or "").strip()
                for t in tools
                if isinstance(t, dict)
            }
            calls = _extract_text_tool_calls(content, valid_names)
            if calls:
                content = ""
        t_in = int(data.get("prompt_eval_count") or estimate_tokens(json.dumps(ollama_msgs)))
        t_out = int(data.get("eval_count") or estimate_tokens(raw_content))
        return LLMResponse(
            content=content, tool_calls=calls, tokens_in=t_in, tokens_out=t_out, raw=data,
            truncated=str(data.get("done_reason") or "") == "length",
        )


class OpenAICompatProvider(LLMProvider):
    """OpenAI-compatible `/chat/completions` provider reading key from `os.environ`."""

    def __init__(self, config: ProviderConfig, name: str = "openai") -> None:
        self.name = name
        self.config = config
        self.model = config.model
        self.base_url = config.base_url.rstrip("/")

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
        temperature: float = 0.1,
    ) -> LLMResponse:
        api_key = _require_api_key(self.name, self.config.api_key_env)
        oai_msgs: list[dict[str, Any]] = []
        for m in messages:
            role = m.get("role", "user")
            if role == "assistant" and m.get("tool_calls"):
                oai_msgs.append(
                    {
                        "role": "assistant",
                        "content": m.get("content") or None,
                        "tool_calls": [
                            {
                                "id": tc.get("id", f"call_{i}"),
                                "type": "function",
                                "function": {
                                    "name": tc["name"],
                                    "arguments": json.dumps(tc.get("arguments", {}), ensure_ascii=False),
                                },
                            }
                            for i, tc in enumerate(m["tool_calls"])
                        ],
                    }
                )
            elif role == "tool":
                oai_msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": m.get("tool_call_id", "call_0"),
                        "content": str(m.get("content") or ""),
                    }
                )
            else:
                oai_msgs.append({"role": role, "content": str(m.get("content") or "")})

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": oai_msgs,
            "temperature": temperature,
        }
        if tools:
            payload["tools"] = tools
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        data = _http_post_json(
            f"{self.base_url}/chat/completions",
            payload,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=self.config.timeout_seconds,
        )
        choices = data.get("choices") or [{}]
        msg = choices[0].get("message") or {}
        content = str(msg.get("content") or "")
        calls: list[LLMToolCall] = []
        for idx, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            calls.append(
                LLMToolCall(
                    id=str(tc.get("id") or _new_call_id("oai")),
                    name=str(fn.get("name") or ""),
                    arguments=_parse_args(fn.get("arguments")),
                )
            )
        usage = data.get("usage") or {}
        t_in = int(usage.get("prompt_tokens") or estimate_tokens(json.dumps(oai_msgs)))
        t_out = int(usage.get("completion_tokens") or estimate_tokens(content))
        return LLMResponse(
            content=content, tool_calls=calls, tokens_in=t_in, tokens_out=t_out, raw=data,
            truncated=str(choices[0].get("finish_reason") or "") == "length",
        )


ANTHROPIC_API_VERSION = "2026-10-21"

# Ways to ask for "no thinking", most common first. Which one a model accepts is not guessed from its
# name: a 400 that mentions `thinking` moves to the next form, and the form that works is kept.
# (`None` = send nothing: some models always think.)
_ANTHROPIC_NO_THINKING: tuple[dict[str, str] | None, ...] = ({"type": "disabled"}, {"type": "between_tools"}, None)


def _anthropic_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """Convert harness messages to the Messages API shape: `(system text, messages)`.

    Three API rules that a one-to-one mapping breaks:
    - every result of one assistant turn travels in ONE user message, results first, text after;
    - no empty text block and no empty message;
    - the conversation ends on a user turn (current models refuse a trailing assistant turn).
    """
    system_parts: list[str] = []
    out: list[dict[str, Any]] = []

    def push(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": list(blocks)})

    for m in messages:
        role = m.get("role", "user")
        text = str(m.get("content") or "")
        if role == "system":
            if text.strip():
                system_parts.append(text)
        elif role == "tool":
            images = [
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": str(img["media_type"]),
                        "data": str(img["data"]),
                    },
                }
                for img in (m.get("images") or [])
                if isinstance(img, dict) and img.get("data") and img.get("media_type")
            ]
            body: Any = text or "(no output)"
            if images:
                body = [{"type": "text", "text": text or "(image)"}, *images]
            push(
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": str(m.get("tool_call_id") or "toolu_0"),
                        "content": body,
                    }
                ],
            )
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            for tb in m.get("thinking_blocks") or []:
                if isinstance(tb, dict) and tb.get("type") in {"thinking", "redacted_thinking"}:
                    blocks.append(dict(tb))
            if text.strip():
                blocks.append({"type": "text", "text": text})
            for i, tc in enumerate(m.get("tool_calls") or []):
                args = tc.get("arguments")
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(tc.get("id") or f"toolu_{i}"),
                        "name": str(tc.get("name") or ""),
                        "input": args if isinstance(args, dict) else {},
                    }
                )
            push("assistant", blocks)
        elif text.strip():
            push("user", [{"type": "text", "text": text}])

    if out and out[-1]["role"] == "assistant":
        out.append({"role": "user", "content": [{"type": "text", "text": "Continue."}]})
    return "\n\n".join(system_parts), out


class AnthropicProvider(LLMProvider):
    """Anthropic Messages API provider reading key from `os.environ` (standard library only).

    What it does not do: thinking blocks are read and dropped, never sent back. The agent rewrites its
    history (compaction, rewind), and a replayed thinking block is only valid on an unchanged history;
    dropping all of them is the form the API accepts. With `think = false` (default) it asks the model
    not to think at all, which also avoids paying for reasoning that the next step cannot reuse.
    """

    def __init__(self, config: ProviderConfig, name: str = "anthropic") -> None:
        self.name = name
        self.config = config
        self.model = config.model
        self.base_url = config.base_url.rstrip("/")
        self._no_thinking_form = 0  # index in _ANTHROPIC_NO_THINKING that this model accepted so far

    def _post(self, payload: dict[str, Any], api_key: str) -> dict[str, Any]:
        headers = {"x-api-key": api_key, "anthropic-version": ANTHROPIC_API_VERSION}
        while True:
            form = None if self.config.think else _ANTHROPIC_NO_THINKING[self._no_thinking_form]
            body = dict(payload)
            if form is not None:
                body["thinking"] = form
            try:
                return _http_post_json(
                    f"{self.base_url}/messages", body, headers=headers, timeout=self.config.timeout_seconds
                )
            except LLMProviderError as exc:
                refused_form = form is not None and "HTTP 400" in str(exc) and "thinking" in str(exc).lower()
                if refused_form and self._no_thinking_form < len(_ANTHROPIC_NO_THINKING) - 1:
                    self._no_thinking_form += 1
                    continue
                raise

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
        temperature: float = 0.1,
    ) -> LLMResponse:
        # `temperature` is accepted for interface compatibility and NOT sent: API version 2026-10-21
        # rejects sampling parameters on every model, and current models rejected 0.1 before that.
        api_key = _require_api_key(self.name, self.config.api_key_env)
        sys_text, ant_msgs = _anthropic_messages(messages)
        if json_mode:
            sys_text = (sys_text + "\nRespond strictly with valid JSON.").strip()
        if not ant_msgs:
            ant_msgs = [{"role": "user", "content": [{"type": "text", "text": "Continue."}]}]

        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max(256, int(self.config.max_output_tokens)),
            "messages": ant_msgs,
        }
        if self.config.effort:
            payload["output_config"] = {"effort": self.config.effort}

        # The cache only pays in the tool loop, where the same start of prompt is sent at every step.
        # A one-shot call (indexing a file, extracting a lesson) would pay the write premium for nothing.
        use_cache = bool(self.config.prompt_cache and tools)
        if sys_text:
            if use_cache:
                payload["system"] = [{"type": "text", "text": sys_text, "cache_control": {"type": "ephemeral"}}]
            else:
                payload["system"] = sys_text
        if tools:
            payload["tools"] = [
                {
                    "name": t["function"]["name"],
                    "description": t["function"].get("description", ""),
                    "input_schema": t["function"].get("parameters", {"type": "object"}),
                }
                for t in tools
            ]
        if use_cache:
            # Three read points: tools + system (above), the first user message (the context pack, fixed
            # for the whole turn), and the moving end of the conversation (automatic).
            first_user = ant_msgs[0]["content"]
            if ant_msgs[0]["role"] == "user" and first_user:
                first_user[-1] = {**first_user[-1], "cache_control": {"type": "ephemeral"}}
            payload["cache_control"] = {"type": "ephemeral"}

        data = self._post(payload, api_key)

        texts: list[str] = []
        calls: list[LLMToolCall] = []
        thinking_blocks: list[dict[str, Any]] = []
        for block in data.get("content") or []:
            btype = block.get("type")
            if btype == "text":
                texts.append(str(block.get("text") or ""))
            elif btype in {"thinking", "redacted_thinking"}:
                thinking_blocks.append(dict(block))
            elif btype == "tool_use":
                calls.append(
                    LLMToolCall(
                        id=str(block.get("id") or _new_call_id("toolu")),
                        name=str(block.get("name") or ""),
                        arguments=_parse_args(block.get("input")),
                    )
                )
        content = "\n".join(texts).strip()
        stop_reason = str(data.get("stop_reason") or "")
        if stop_reason == "refusal":
            # A safety classifier declined: a normal HTTP 200 whose content must not be trusted.
            category = str((data.get("stop_details") or {}).get("category") or "unspecified")
            content = f"[PROVIDER_REFUSAL] The model declined this request (category: {category})."
            calls = []

        usage = data.get("usage") or {}
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        cache_write = int(usage.get("cache_creation_input_tokens") or 0)
        uncached = usage.get("input_tokens")
        if uncached is None:
            t_in = estimate_tokens(json.dumps(ant_msgs))
        else:
            # `input_tokens` is only what was NOT served from or written to the cache.
            t_in = int(uncached) + cache_read + cache_write
        t_out = int(usage.get("output_tokens") or estimate_tokens(content))
        return LLMResponse(
            content=content, tool_calls=calls, tokens_in=t_in, tokens_out=t_out, raw=data,
            truncated=stop_reason == "max_tokens",
            cache_read_tokens=cache_read, cache_write_tokens=cache_write,
            thinking_blocks=thinking_blocks,
        )


class GeminiProvider(LLMProvider):
    """Gemini REST `generateContent` provider reading key from `os.environ`."""

    def __init__(self, config: ProviderConfig, name: str = "gemini") -> None:
        self.name = name
        self.config = config
        self.model = config.model
        self.base_url = config.base_url.rstrip("/")

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
        temperature: float = 0.1,
    ) -> LLMResponse:
        api_key = _require_api_key(self.name, self.config.api_key_env)
        system_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        for m in messages:
            role = m.get("role", "user")
            if role == "system":
                system_parts.append(str(m.get("content") or ""))
            elif role == "assistant":
                parts: list[dict[str, Any]] = []
                if m.get("content"):
                    parts.append({"text": str(m["content"])})
                for tc in m.get("tool_calls") or []:
                    parts.append(
                        {"functionCall": {"name": tc["name"], "args": tc.get("arguments", {})}}
                    )
                contents.append({"role": "model", "parts": parts or [{"text": ""}]})
            elif role == "tool":
                contents.append(
                    {
                        "role": "user",
                        "parts": [
                            {
                                "functionResponse": {
                                    "name": m.get("name", "tool"),
                                    "response": {"result": str(m.get("content") or "")},
                                }
                            }
                        ],
                    }
                )
            else:
                contents.append({"role": "user", "parts": [{"text": str(m.get("content") or "")}]})

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": temperature},
        }
        if json_mode:
            payload["generationConfig"]["responseMimeType"] = "application/json"
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t["function"]["name"],
                            "description": t["function"].get("description", ""),
                            "parameters": t["function"].get("parameters", {"type": "object"}),
                        }
                        for t in tools
                    ]
                }
            ]

        url = f"{self.base_url}/models/{self.model}:generateContent"
        data = _http_post_json(
            url,
            payload,
            headers={"x-goog-api-key": api_key},
            timeout=self.config.timeout_seconds,
        )
        candidates = data.get("candidates") or [{}]
        parts = (candidates[0].get("content") or {}).get("parts") or []
        texts: list[str] = []
        calls: list[LLMToolCall] = []
        for idx, part in enumerate(parts):
            if "text" in part:
                texts.append(str(part["text"]))
            elif "functionCall" in part:
                fc = part["functionCall"]
                calls.append(
                    LLMToolCall(
                        id=str(fc.get("id") or _new_call_id("gem")),
                        name=str(fc.get("name") or ""),
                        arguments=_parse_args(fc.get("args")),
                    )
                )
        content = "\n".join(texts).strip()
        usage = data.get("usageMetadata") or {}
        t_in = int(usage.get("promptTokenCount") or estimate_tokens(json.dumps(contents)))
        t_out = int(usage.get("candidatesTokenCount") or estimate_tokens(content))
        return LLMResponse(
            content=content, tool_calls=calls, tokens_in=t_in, tokens_out=t_out, raw=data,
            truncated=str(candidates[0].get("finishReason") or "") == "MAX_TOKENS",
        )


class MockLLMProvider(LLMProvider):
    """Deterministic scriptable provider for offline unit and end-to-end tests."""

    def __init__(
        self,
        responses: list[LLMResponse] | None = None,
        handler: Callable[[list[dict[str, Any]], list[dict[str, Any]] | None, bool], LLMResponse]
        | None = None,
        model: str = "mock-model",
    ) -> None:
        self.name = "mock"
        self.model = model
        self._queue: deque[LLMResponse] = deque(responses or [])
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def push(self, response: LLMResponse) -> None:
        self._queue.append(response)

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
        temperature: float = 0.1,
    ) -> LLMResponse:
        self.calls.append({"messages": messages, "tools": tools, "json_mode": json_mode})
        if self._queue:
            resp = self._queue.popleft()
        elif self._handler is not None:
            resp = self._handler(messages, tools, json_mode)
        else:
            resp = LLMResponse(content="{}", tokens_in=20, tokens_out=10)

        if resp.tokens_in == 0:
            resp.tokens_in = estimate_tokens(json.dumps(messages, ensure_ascii=False))
        if resp.tokens_out == 0:
            resp.tokens_out = max(5, estimate_tokens(resp.content))
        return resp


# Tools whose arguments leave the machine: vaulted values are never put back into them.
_NETWORK_TOOLS = frozenset({"web"})


class PIIRedactingProvider(LLMProvider):
    """Wraps a non-local LLM provider to redact PII before sending and restore locally."""

    def __init__(
        self,
        inner: LLMProvider,
        redactor: PIIRedactor,
        restore_in_responses: bool = True,
        explain_placeholders: bool = True,
    ) -> None:
        self.inner = inner
        self.redactor = redactor
        self.restore_in_responses = restore_in_responses
        self.explain_placeholders = explain_placeholders
        self.name = inner.name
        self.model = inner.model

    @property
    def session_id(self) -> str:
        return self.redactor.session_id

    def close(self) -> None:
        self.redactor.close()

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
        temperature: float = 0.1,
    ) -> LLMResponse:
        # Base64 pictures must not be corrupted by phone/card regexes; strip and reattach intact.
        pictures = {i: m["images"] for i, m in enumerate(messages) if isinstance(m, dict) and m.get("images")}
        stripped = [{k: v for k, v in m.items() if k != "images"} if i in pictures else m for i, m in enumerate(messages)]
        redacted_messages, _ = self.redactor.redact_value(stripped)
        for i, images in pictures.items():
            redacted_messages[i] = {**redacted_messages[i], "images": images}
        if self.explain_placeholders and tools:
            for index, message in enumerate(redacted_messages):
                if message.get("role") == "system":
                    content = str(message.get("content") or "")
                    if MODEL_NOTICE not in content:
                        redacted_messages[index] = {
                            **message,
                            "content": f"{content}\n\n{MODEL_NOTICE}" if content else MODEL_NOTICE,
                        }
                    break
            else:
                redacted_messages.insert(0, {"role": "system", "content": MODEL_NOTICE})
        resp = self.inner.chat(
            redacted_messages,
            tools=tools,
            json_mode=json_mode,
            temperature=temperature,
        )
        if not self.restore_in_responses:
            return resp

        content = resp.content
        if content:
            if json_mode:
                try:
                    parsed = json.loads(content)
                    content = json.dumps(self.redactor.restore_value(parsed), ensure_ascii=False)
                except json.JSONDecodeError:
                    content = self.redactor.restore_text(content)
            else:
                content = self.redactor.restore_text(content)

        restored_calls = [
            LLMToolCall(
                id=tc.id,
                name=tc.name,
                arguments=(
                    tc.arguments
                    if tc.name.strip().lower() in _NETWORK_TOOLS
                    else self.redactor.restore_value(tc.arguments)
                ),
            )
            for tc in resp.tool_calls
        ]
        return LLMResponse(
            content=content,
            tool_calls=restored_calls,
            tokens_in=resp.tokens_in,
            tokens_out=resp.tokens_out,
            raw=resp.raw,
            truncated=resp.truncated,
            cache_read_tokens=resp.cache_read_tokens,
            cache_write_tokens=resp.cache_write_tokens,
            thinking_blocks=list(getattr(resp, "thinking_blocks", []) or []),
        )


def build_provider(
    config: SpiderConfig,
    provider_name: str | None = None,
    model_override: str | None = None,
) -> LLMProvider:
    """Instantiate an `LLMProvider`, wrapping remote APIs with automatic PII redaction."""
    name = provider_name or config.default_provider or "ollama"
    p_cfg = config.providers.get(name)
    if p_cfg is None:
        raise LLMProviderError(f"Unknown provider in .spider/config.toml: {name!r}")

    effective = ProviderConfig(
        kind=p_cfg.kind,
        model=model_override or p_cfg.model,
        base_url=p_cfg.base_url,
        api_key_env=p_cfg.api_key_env,
        timeout_seconds=p_cfg.timeout_seconds,
        think=p_cfg.think,
        max_output_tokens=p_cfg.max_output_tokens,
        num_ctx=p_cfg.num_ctx,
        redact=p_cfg.redact,
        prompt_cache=p_cfg.prompt_cache,
        effort=p_cfg.effort,
        initial_tier=p_cfg.initial_tier,
        price_input_per_mtok=p_cfg.price_input_per_mtok,
        price_output_per_mtok=p_cfg.price_output_per_mtok,
        price_cache_read_per_mtok=p_cfg.price_cache_read_per_mtok,
        price_cache_write_per_mtok=p_cfg.price_cache_write_per_mtok,
    )
    if effective.kind == "ollama":
        provider: LLMProvider = OllamaProvider(effective, name=name)
    elif effective.kind in {"openai", "openai_compat"}:
        provider = OpenAICompatProvider(effective, name=name)
    elif effective.kind == "anthropic":
        provider = AnthropicProvider(effective, name=name)
    elif effective.kind == "gemini":
        provider = GeminiProvider(effective, name=name)
    else:
        raise LLMProviderError(f"Unsupported provider kind: {effective.kind!r}")

    # Only a plain local Ollama is known to keep the text on this machine. Any other endpoint, even on
    # localhost (LiteLLM and similar proxies forward to remote APIs), is redacted unless told otherwise.
    policy = (effective.redact or "auto").strip().lower()
    plain_local_model = effective.kind == "ollama" and is_local_url(effective.base_url)
    wants_redaction = policy == "always" or (policy != "never" and not plain_local_model)
    if config.privacy.redact_pii_for_remote_apis and wants_redaction:
        redactor = PIIRedactor(
            custom_terms=config.privacy.custom_terms,
            allowlist=config.privacy.allowlist,
            extra_secret_env_vars=config.configured_secret_env_vars(),
            disabled_categories=config.privacy.disabled_categories(),
            redact_tabular_columns=config.privacy.redact_tabular_columns,
        )
        return PIIRedactingProvider(
            inner=provider,
            redactor=redactor,
            restore_in_responses=config.privacy.restore_pii_in_responses,
            explain_placeholders=config.privacy.explain_placeholders,
        )

    return provider
