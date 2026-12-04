"""Unique UUID tool-call envelope formatting, launch tracking, and deduplication."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

_ENVELOPE_RE = re.compile(
    r"^<([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\s+([A-Za-z0-9_.-]+)>(.*)</\1>$",
    re.DOTALL,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(slots=True)
class ToolExecutionRecord:
    """Audit record for every tool invocation attempt (launched or duplicate-blocked)."""

    call_uuid: str
    turn_number: int
    step_number: int
    provider_call_id: str
    tool_name: str
    args_hash: str
    state_epoch: int
    launched: bool
    status: str  # "succeeded" | "failed" | "duplicate_blocked"
    duplicate_of_uuid: str | None = None
    created_at: str = field(default_factory=_utc_now_iso)


def canonical_args_hash(tool_name: str, arguments: dict[str, Any] | None) -> str:
    """Compute a deterministic SHA-256 fingerprint for a tool call."""
    payload = {"tool": tool_name.strip().lower(), "args": arguments or {}}
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def format_tool_envelope(call_uuid: str, tool_name: str, body: str) -> str:
    """Wrap tool output in `<{uuid} {tool}>{body}</{uuid}>`, escaping closing tag collisions."""
    closing_tag = f"</{call_uuid}>"
    safe_body = body.replace(closing_tag, f"&lt;/{call_uuid}&gt;")
    return f"<{call_uuid} {tool_name}>{safe_body}</{call_uuid}>"


def parse_tool_envelope(text: str) -> tuple[str, str, str] | None:
    """Parse `<{uuid} {tool}>{body}</{uuid}>` and return `(uuid, tool_name, body)` if valid."""
    match = _ENVELOPE_RE.match(text.strip())
    if not match:
        return None
    return match.group(1), match.group(2), match.group(3)


class ToolExecutionTracker:
    """Generates unique UUIDs, tracks tool launch state, and blocks duplicate calls."""

    def __init__(self) -> None:
        self.state_epoch: int = 0
        self.used_uuids: set[str] = set()
        self.by_key: dict[tuple[str, str, int], ToolExecutionRecord] = {}
        self.by_provider_id: dict[str, ToolExecutionRecord] = {}
        self.records: list[ToolExecutionRecord] = []
        self.outputs: dict[str, str] = {}

    def remember_output(self, call_uuid: str, body: str, max_chars: int = 12_000) -> None:
        """Keep the raw result of a launched call so an identical call can be answered from it."""
        self.outputs[call_uuid] = body[:max_chars]

    def new_uuid(self) -> str:
        """Allocate a fresh UUIDv4 guaranteed unique within this tracker."""
        while True:
            candidate = str(uuid.uuid4())
            if candidate not in self.used_uuids:
                self.used_uuids.add(candidate)
                return candidate

    def check_duplicate(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        provider_call_id: str = "",
    ) -> ToolExecutionRecord | None:
        """Return the original record if this call duplicates a previous launch in the same state."""
        args_hash = canonical_args_hash(tool_name, arguments)
        prior = self.by_provider_id.get(provider_call_id) if provider_call_id else None
        if prior is not None and prior.args_hash == args_hash:
            # Same provider id AND same call: a replay. A reused id with different arguments is a new call.
            return prior
        key = (tool_name.strip().lower(), args_hash, self.state_epoch)
        return self.by_key.get(key)

    def record_blocked(
        self,
        turn_number: int,
        step_number: int,
        tool_name: str,
        arguments: dict[str, Any] | None,
        provider_call_id: str,
        original: ToolExecutionRecord,
        original_mutated: bool = False,
    ) -> tuple[ToolExecutionRecord, str]:
        """Record a blocked duplicate attempt (`launched=False`) and format its UUID envelope.

        `original_mutated` says the first call changed a file: the notice must then say that the change
        is already on disk, otherwise `status=failed` (its check failed) reads as "the edit failed".
        """
        notice_uuid = self.new_uuid()
        args_hash = canonical_args_hash(tool_name, arguments)
        rec = ToolExecutionRecord(
            call_uuid=notice_uuid,
            turn_number=turn_number,
            step_number=step_number,
            provider_call_id=provider_call_id,
            tool_name=tool_name,
            args_hash=args_hash,
            state_epoch=self.state_epoch,
            launched=False,
            status="duplicate_blocked",
            duplicate_of_uuid=original.call_uuid,
        )
        self.records.append(rec)
        cached = self.outputs.get(original.call_uuid)
        if original_mutated:
            verdict = (
                "Its check failed: this change does not fix the problem, so try a different one."
                if original.status == "failed"
                else "Nothing more to do for this change."
            )
            body = (
                f"[DUPLICATE_BLOCKED] This exact '{tool_name}' change was ALREADY APPLIED "
                f"(uuid={original.call_uuid}): the file contains it, so it was not applied twice. {verdict}"
                + (f" Its result is repeated below.\n{cached}" if cached is not None else "")
            )
        elif cached is not None:
            # The earlier result may have been compacted out of the prompt: give it back instead of a dead end.
            body = (
                f"[DUPLICATE_BLOCKED] Identical '{tool_name}' call already ran "
                f"(uuid={original.call_uuid}, status={original.status}); not executed again. "
                f"Its result is repeated below.\n{cached}"
            )
        else:
            body = (
                f"[DUPLICATE_BLOCKED] Identical '{tool_name}' call was already launched "
                f"(uuid={original.call_uuid}, status={original.status}). "
                "Reuse the previous result instead of repeating the call."
            )
        return rec, format_tool_envelope(notice_uuid, tool_name, body)

    def record_launched(
        self,
        turn_number: int,
        step_number: int,
        call_uuid: str,
        tool_name: str,
        arguments: dict[str, Any] | None,
        provider_call_id: str,
        status: str,
        mutated_workspace: bool = False,
    ) -> ToolExecutionRecord:
        """Record a launched tool execution and advance `state_epoch` if workspace mutated."""
        self.used_uuids.add(call_uuid)
        norm_tool = tool_name.strip().lower()
        args_hash = canonical_args_hash(norm_tool, arguments)
        epoch_used = self.state_epoch
        rec = ToolExecutionRecord(
            call_uuid=call_uuid,
            turn_number=turn_number,
            step_number=step_number,
            provider_call_id=provider_call_id,
            tool_name=tool_name,
            args_hash=args_hash,
            state_epoch=epoch_used,
            launched=True,
            status=status,
            duplicate_of_uuid=None,
        )
        self.by_key[(norm_tool, args_hash, epoch_used)] = rec
        if provider_call_id:
            self.by_provider_id[provider_call_id] = rec
        self.records.append(rec)

        if mutated_workspace:
            next_epoch = epoch_used + 1
            # Keep blocking an immediate repeat of the exact same mutating write/edit
            self.by_key[(norm_tool, args_hash, next_epoch)] = rec
            self.state_epoch = next_epoch

        return rec
