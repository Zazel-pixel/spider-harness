"""Provider calls and metering. Remote requests are stateless and never retried."""

from dataclasses import asdict, dataclass
from decimal import Decimal
from http.client import HTTPException
import json
import time
import os
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .ledger import SpendLimit


class ModelError(RuntimeError):
    pass


class BudgetExhausted(ModelError):
    pass


class LocalOutputLimit(ModelError):
    """A metered local response stopped at its output limit."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, *args, **kwargs):
        return None


HTTP = build_opener(ProxyHandler({}), NoRedirect())
OLLAMA = "http://127.0.0.1:11434"
MILLION = Decimal(1_000_000)


def http_json(url, payload=None, *, headers=None, timeout=45):
    body = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    request = Request(url, data=body, headers={"Content-Type": "application/json", **(headers or {})})
    # Up to 3 attempts on a transient error (429, 5xx, connection refused). No retry after a timeout:
    # the request may have been processed and billed.
    for attempt in range(3):
        try:
            with HTTP.open(request, timeout=timeout) as response:
                value = json.loads(response.read(4_000_001))
            break
        except HTTPError as error:
            if attempt < 2 and (error.code == 429 or error.code >= 500):
                time.sleep(4 * (attempt + 1))
                continue
            raise ModelError(f"Provider returned HTTP {error.code}") from error
        except URLError as error:
            if attempt < 2 and isinstance(error.reason, ConnectionRefusedError):
                time.sleep(4 * (attempt + 1))
                continue
            raise ModelError(f"Provider request failed ({type(error).__name__})") from error
        except (OSError, ValueError) as error:
            raise ModelError(f"Provider request failed ({type(error).__name__})") from error
    if not isinstance(value, dict):
        raise ModelError("Provider response is not a JSON object")
    return value


def check_ollama_model(model):
    tags = http_json(f"{OLLAMA}/api/tags", timeout=5).get("models", [])
    matches = [item for item in tags if model in (item.get("model"), item.get("name"))]
    if not matches or "cloud" in model.lower() or any(
        item.get("remote_host") or item.get("remote_model") for item in matches
    ):
        raise ModelError(f"Select an installed, local Ollama model ({model!r})")


@dataclass(frozen=True)
class Rates:
    input: Decimal = Decimal(0)
    output: Decimal = Decimal(0)
    cached: Decimal = Decimal(0)
    cache_write: Decimal = Decimal(0)


@dataclass
class Usage:
    calls: int = 0
    input: int = 0
    output: int = 0
    cached: int = 0
    cache_write: int = 0
    uncertain: int = 0
    usd: Decimal = Decimal(0)

    @property
    def tokens(self):
        return self.input + self.output

    def delta(self, previous):
        return Usage(**{key: value - getattr(previous, key) for key, value in asdict(self).items()})

    def report(self):
        return {**asdict(self), "usd": str(self.usd), "tokens": self.tokens}


def token_count(value, name):
    count = value.get(name)
    if type(count) is not int or count < 0:
        raise ModelError(f"Provider omitted a valid token count ({name})")
    return count


def openai_counts(usage):
    if not isinstance(usage, dict):
        raise ModelError("OpenAI response did not contain usage")
    details = usage.get("input_tokens_details") or {}
    return (token_count(usage, "input_tokens"), token_count(usage, "output_tokens"),
            token_count(details, "cached_tokens") if "cached_tokens" in details else 0,
            token_count(details, "cache_write_tokens") if "cache_write_tokens" in details else 0)


def anthropic_counts(usage):
    if not isinstance(usage, dict):
        raise ModelError("Anthropic response did not contain usage")
    cache = {name: usage.get(name) or 0
             for name in ("cache_read_input_tokens", "cache_creation_input_tokens")}
    cached = token_count(cache, "cache_read_input_tokens")
    written = token_count(cache, "cache_creation_input_tokens")
    return (token_count(usage, "input_tokens") + cached + written,
            token_count(usage, "output_tokens"), cached, written)


# Anthropic models that receive structured outputs.
STRUCTURED_MODELS = frozenset({"claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"})


def anthropic_effort(model, *, light_review=False):
    if model == "claude-haiku-5-5":
        thinking = "disabled" if light_review else "adaptive"
        return {"thinking": {"type": thinking}, "output_config": {"effort": "low"}}
    if model in {"claude-opus-5-5", "claude-sonnet-5-5"}:
        return {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}
    return {}


REVIEW_FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["finish", "inspect", "repair", "stop"]},
            "summary": {"type": "string"},
            "path": {"type": "string"},
            "quote": {"type": "string"},
            "items": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "const": "read"},
                    "path": {"type": "string"},
                    "match": {"type": "string"},
                    "start": {"type": "integer"},
                },
                "required": ["kind", "path"],
                "additionalProperties": False,
            }},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}

FINAL_REVIEW_FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["finish", "repair", "stop"]},
            "summary": {"type": "string"},
            "path": {"type": "string"},
            "quote": {"type": "string"},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}

RECONSIDER_FORMAT = {
    **FINAL_REVIEW_FORMAT,
    "schema": {
        **FINAL_REVIEW_FORMAT["schema"],
        "properties": {
            **FINAL_REVIEW_FORMAT["schema"]["properties"],
            "action": {"type": "string", "enum": ["retract", "repair", "stop"]},
            "confirm_deleted": {"type": "boolean"},
        },
    },
}

CODE_RECONSIDER_READ_SCHEMA = {
    **RECONSIDER_FORMAT["schema"],
    "properties": {
        **RECONSIDER_FORMAT["schema"]["properties"],
        "action": {"type": "string", "enum": ["retract", "repair", "stop", "inspect"]},
        "items": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "const": "read"},
                "path": {"type": "string"},
                "start": {"type": "integer"},
                "match": {"type": "string"},
            },
            "required": ["kind", "path"],
            "additionalProperties": False,
        }},
    },
}

CODE_RECONSIDER_SUPPORT_SCHEMA = {
    **RECONSIDER_FORMAT["schema"],
    "properties": {
        "action": RECONSIDER_FORMAT["schema"]["properties"]["action"],
        "summary": {"type": "string"},
        "quote": {"type": "string"},
        "support_path": {"type": "string"},
        "support_line": {"type": "integer"},
    },
    "required": ["action", "summary"],
}

DRAFT_RECONSIDER_SCHEMA = {
    **RECONSIDER_FORMAT["schema"],
    "properties": {
        **RECONSIDER_FORMAT["schema"]["properties"],
        "quote_ref": {"type": "string", "const": "finding_quote"},
    },
}

WORK_FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["finish", "stop", "inspect", "change", "delegate"]},
            "summary": {"type": "string"},
            "instruction": {"type": "string"},
            "items": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["list", "read", "search"]},
                    "path": {"type": "string"},
                    "match": {"type": "string"},
                    "start": {"type": "integer"},
                    "query": {"type": "string"},
                    "end": {"type": "integer"},
                    "old": {"type": "string"},
                    "new": {"type": "string"},
                    "create": {"type": "boolean"},
                },
                "additionalProperties": False,
            }},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}

SUPERVISOR_DELEGATION_SCHEMA = {
    **WORK_FORMAT["schema"],
    "properties": {
        **WORK_FORMAT["schema"]["properties"],
        "action": {"type": "string", "enum": ["inspect", "delegate", "stop"]},
    },
}

RECOVERY_FORMAT = {
    **WORK_FORMAT,
    "schema": {
        **WORK_FORMAT["schema"],
        "properties": {
            **WORK_FORMAT["schema"]["properties"],
            "action": {"type": "string", "enum": ["change", "delegate", "stop"]},
        },
    },
}

FOCUSED_FOLLOWUP_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["change", "inspect", "stop"]},
        "summary": {"type": "string"},
        "items": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["read"]},
                "path": {"type": "string"},
                "start": {"type": "integer"},
                "match": {"type": "string"},
                "end": {"type": "integer"},
                "new": {"type": "string"},
            },
            "additionalProperties": False,
        }},
    },
    "required": ["action"],
    "additionalProperties": False,
}

FOCUSED_EDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["change", "stop"]},
        "summary": {"type": "string"},
        "items": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "path": {"type": "string"}, "start": {"type": "integer"},
                "end": {"type": "integer"}, "new": {"type": "string"},
            },
            "required": ["path", "start", "end", "new"],
            "additionalProperties": False,
        }},
    },
    "required": ["action"],
    "additionalProperties": False,
}


def mutant_format(base):
    schema = base["schema"]
    properties = schema["properties"]
    return {**base, "schema": {**schema, "properties": {
        **properties,
        "action": {"type": "string", "enum": [*properties["action"]["enum"], "mutate"]},
        "operation": {"type": "string", "enum": ["set", "clear"]},
        "style": {"type": "string"},
    }}}


MUTANT_WORK_FORMAT = mutant_format(WORK_FORMAT)
MUTANT_RECOVERY_FORMAT = mutant_format(RECOVERY_FORMAT)


def direct_format(base):
    schema = base["schema"]
    properties = schema["properties"]
    action = properties["action"]
    return {**base, "schema": {**schema, "properties": {
        **properties, "action": {**action, "enum": [name for name in action["enum"] if name != "delegate"]},
    }}}


def workbook_format(base):
    schema = base["schema"]
    properties = schema["properties"]
    items = properties["items"]
    entry = items["items"]
    fields = entry["properties"]
    kinds = fields["kind"].get("enum", ["read"])
    fields = {**fields, "kind": {"type": "string", "enum": [*kinds, "sheet"]},
              "sheet": {"type": "string"}}
    if "change" in properties["action"]["enum"]:
        fields["cells_json"] = {"type": "string"}
    return {**base, "schema": {**schema, "properties": {
        **properties, "items": {**items, "items": {**entry, "properties": fields}},
    }}}


ROUTE_FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object", "properties": {
            "mode": {"type": "string", "enum": ["econome", "vorace"]},
            "reason": {"type": "string"},
        },
        "required": ["mode", "reason"], "additionalProperties": False,
    },
}

_FORMATS = {"review": REVIEW_FORMAT, "draft_review": REVIEW_FORMAT,
            "final_review": FINAL_REVIEW_FORMAT, "reconsider": RECONSIDER_FORMAT,
            "work": WORK_FORMAT, "recovery": RECOVERY_FORMAT, "mutant_work": MUTANT_WORK_FORMAT,
            "mutant_recovery": MUTANT_RECOVERY_FORMAT, "direct_work": direct_format(WORK_FORMAT),
            "direct_recovery": direct_format(RECOVERY_FORMAT), "route": ROUTE_FORMAT}


class Frontier:
    def __init__(self, provider, model, *, rates=Rates(), usd_cap=Decimal(0),
                 input_bytes=5000, output_tokens=1200, timeout=60, context=8192, ledger=None):
        self.provider = provider
        self.model = model
        self.rates = rates
        self.usd_cap = usd_cap
        self.input_bytes = input_bytes
        self.output_tokens = output_tokens
        self.timeout = timeout
        self.context = context
        self.usage = Usage()
        self.stopped = False
        self.ledger = ledger
        key_names = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}
        if provider in key_names:
            key_name = key_names[provider]
            self.key = os.environ.get(key_name)
            if not self.key:
                raise ModelError(f"{key_name} is missing, use the corresponding skm profile")
        elif provider != "ollama":
            raise ValueError(f"Unknown provider {provider!r}")

    def call(self, system, prompt, *, light_review=False, phase=None, input_bytes=None, output_tokens=None,
             format_schema=None):
        guard = getattr(self, "guard", None)
        if guard is not None:
            # Last safety net of the cocoon: everything sent to the cloud model is masked here, even when
            # the caller forgot to; placeholders already in place are left unchanged.
            system, prompt = guard.mask_text(system), guard.mask_text(prompt)
        message_bytes = len(system.encode()) + len(prompt.encode())
        input_limit = self.input_bytes if input_bytes is None else min(self.input_bytes, input_bytes)
        if message_bytes > input_limit:
            raise BudgetExhausted("Frontier input exceeded the configured byte limit")
        workbook = phase is not None and phase.startswith("xlsx_")
        if workbook:
            phase = phase.removeprefix("xlsx_")
        response_format = None
        if self.provider == "anthropic" and self.model in STRUCTURED_MODELS:
            response_format = _FORMATS.get(phase)
        elif self.provider == "ollama" and (workbook or phase not in {"review", "work", "direct_work"}):
            response_format = _FORMATS.get(phase)
        if format_schema is not None and (
            self.provider == "ollama"
            or self.provider == "anthropic" and self.model in STRUCTURED_MODELS
        ):
            response_format = {"type": "json_schema", "schema": format_schema}
        if workbook and response_format and "items" in response_format["schema"]["properties"]:
            response_format = workbook_format(response_format)
        output_tokens = self.output_tokens if output_tokens is None else min(self.output_tokens, output_tokens)
        if response_format is not None:
            message_bytes += len(json.dumps(response_format, separators=(",", ":")).encode())
            if phase in {"review", "final_review"} and light_review and self.model != "claude-opus-5-5":
                output_tokens = min(output_tokens, 256)
        return self.account(
            message_bytes,
            lambda: self._request(system, prompt, light_review=light_review,
                                  response_format=response_format, output_tokens=output_tokens),
            output_tokens=output_tokens,
        )

    def account(self, message_bytes, request, *, output_tokens=None):
        """Meter one bounded request against the shared benchmark allowance."""
        if self.stopped:
            raise BudgetExhausted("Metering stopped after uncertain provider usage")
        rates = self.rates
        # Reserve one token per UTF-8 byte plus room for provider message framing.
        output_tokens = self.output_tokens if output_tokens is None else output_tokens
        reserve = ((message_bytes + 1024) * max(rates.input, rates.cache_write, rates.cached)
                   + output_tokens * rates.output) / MILLION
        if self.usage.usd + reserve > self.usd_cap:
            raise BudgetExhausted("The next frontier request would exceed the USD cap")
        try:
            reservation = self.ledger.reserve(reserve) if self.ledger else None
        except SpendLimit as error:
            self.stopped = True
            raise BudgetExhausted(str(error)) from error
        except (OSError, ValueError, KeyError) as error:
            self.stopped = True
            raise ModelError("Cannot safely reserve shared Claude usage") from error
        self.usage.calls += 1
        try:
            result, incoming, outgoing, cached, written = request()
            if cached + written > incoming:
                raise ModelError("Provider reported inconsistent cache usage")
        except (AttributeError, HTTPException, LookupError, ModelError, OSError, TypeError, ValueError) as error:
            # The request may already have been billed before transport or decoding failed.
            self.usage.uncertain += 1
            self.usage.usd += reserve
            self.stopped = True
            if isinstance(error, ModelError):
                raise
            raise ModelError(f"Provider response or usage unavailable ({type(error).__name__})") from None
        self.usage.input += incoming
        self.usage.output += outgoing
        self.usage.cached += cached
        self.usage.cache_write += written
        actual = ((incoming - cached - written) * rates.input + outgoing * rates.output
                  + cached * rates.cached + written * rates.cache_write) / MILLION
        self.usage.usd += actual
        if reservation is not None:
            try:
                self.ledger.charge(reservation, actual)
            except (OSError, ValueError, KeyError) as error:
                self.stopped = True
                raise ModelError("Shared usage reservation could not be settled") from error
        if actual > reserve or self.usage.usd > self.usd_cap:
            self.stopped = True
            raise BudgetExhausted("Provider usage exceeded its reserved charge")
        return result

    def _request(self, system, prompt, *, light_review, response_format, output_tokens):
        if self.provider == "openai":
            response = http_json("https://api.openai.com/v1/responses", {
                "model": self.model, "instructions": system, "input": prompt,
                "max_output_tokens": output_tokens, "reasoning": {"effort": "low"},
                "store": False, "service_tier": "default",
            }, headers={"Authorization": f"Bearer {self.key}"}, timeout=self.timeout)
            text = "".join(
                item.get("text", "") for part in response.get("output", [])
                if part.get("type") == "message" for item in part.get("content", [])
                if item.get("type") == "output_text"
            ) if response.get("status") == "completed" else ""
            return (text, *openai_counts(response.get("usage")))
        messages = [{"role": "user", "content": prompt}]
        if self.provider == "anthropic":
            settings = anthropic_effort(self.model, light_review=light_review)
            if response_format is not None:
                settings["output_config"]["format"] = response_format
            response = http_json("https://api.anthropic.com/v1/messages", {
                "model": self.model, "system": system, "messages": messages,
                "max_tokens": output_tokens, **settings,
            }, headers={"x-api-key": self.key, "anthropic-version": "2023-06-01"}, timeout=self.timeout)
            text = "".join(item.get("text", "") for item in response.get("content", [])
                           if item.get("type") == "text") if response.get("stop_reason") != "max_tokens" else ""
            return (text, *anthropic_counts(response.get("usage")))
        output_format = response_format["schema"] if response_format else "json"
        response = http_json(f"{OLLAMA}/api/chat", {
            "model": self.model, "messages": [{"role": "system", "content": system}, *messages],
            "stream": False, "think": False, "format": output_format,
            "options": {"num_ctx": self.context, "num_predict": output_tokens},
        }, timeout=self.timeout)
        text = (response.get("message") or {}).get("content", "")
        if response.get("done_reason") == "length":
            text = ""
        return (text, token_count(response, "prompt_eval_count"),
                token_count(response, "eval_count"), 0, 0)
