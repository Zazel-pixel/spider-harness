"""Thematic self-improvement memory and two-tier turn/global compaction."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .config import SpiderPaths, scrub_secrets
from .db import SpiderDB
from .llm import LLMProvider, LLMProviderError, extract_json_object
from .markdown_store import (
    DEFAULT_PROJECT_TEMPLATE,
    ThemeCard,
    ThemeError,
    TurnSummaryCard,
    read_project_file,
    read_theme_card,
    slugify,
    utc_now_iso,
    write_project_file,
    write_theme_card,
    write_turn_summary_card,
)
from .tokens import estimate_tokens


def extract_error_signature(error_output: str) -> str:
    """Extract the most informative error line from stderr/stdout."""
    if not error_output:
        return ""
    lines = [ln.strip() for ln in error_output.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if any(tok in ln for tok in ("AssertionError", "SyntaxError", "Error", "Exception", "FATAL", "errno")):
            return ln[:220]
    for ln in reversed(lines):
        if any(tok in ln for tok in ("FAILED", "Traceback")):
            return ln[:220]
    return lines[-1][:220] if lines else ""


def _next_error_code(theme_slug: str, existing: list[ThemeError]) -> str:
    prefix = re.sub(r"[^A-Z0-9]+", "", theme_slug.upper())[:6] or "GEN"
    max_num = 0
    for err in existing:
        m = re.search(r"-(\d+)$", err.code)
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"ERR-{prefix}-{max_num + 1:03d}"


def _append_prevention_to_method(method_md: str, prevention: str, code: str) -> str:
    clean_prev = prevention.strip()
    if not clean_prev:
        return method_md
    if clean_prev.lower() in method_md.lower() or code in method_md:
        return method_md
    rule_line = f"- [Learned rule {code}] {clean_prev}"
    base = method_md.strip()
    if not base:
        return rule_line
    return f"{base}\n{rule_line}"


def _one_line(text: Any, limit: int) -> str:
    """Lessons are stored on one line: a newline would be cut (or misread as a new entry) on reload."""
    return " ".join(str(text or "").split())[:limit]


_SIG_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
_SIG_PATH_RE = re.compile(r"(?:/[\w.\-]+)+/([\w.\-]+)")
_SIG_NUM_RE = re.compile(r"\d+")


def _normalize_signature(signature: str) -> str:
    """Same error, same key: addresses, line numbers and temp directories are not part of an error."""
    s = _SIG_HEX_RE.sub("0xN", signature.strip().lower())
    s = _SIG_PATH_RE.sub(r"\1", s)
    s = _SIG_NUM_RE.sub("N", s)
    return " ".join(s.split())


class ThemeMemoryManager:
    """Manages per-theme working methods, error lookup, and automatic self-improvement."""

    def __init__(self) -> None:
        self._counted: set[tuple[str, str]] = set()

    def begin_turn(self, turn_number: int) -> None:
        """Occurrences are counted once per turn: two failures of one incident are not a recurrence."""
        _ = turn_number
        self._counted = set()

    def lookup_known_error(
        self,
        db: SpiderDB,
        error_output: str,
        active_themes: list[str] | None = None,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """Lookup matching thematic errors in SQLite FTS5 (0 tokens)."""
        sig = extract_error_signature(error_output)
        query = f"{sig}\n{error_output[:400]}".strip()
        if not query:
            return []
        return db.search_errors(query, theme_slugs=active_themes or [], limit=limit)

    def record_open_error(
        self,
        paths: SpiderPaths,
        db: SpiderDB,
        theme_slug: str,
        signature: str,
        context_detail: str,
        title: str = "",
    ) -> ThemeError:
        """Immediately record any encountered error into `<theme>.errors.md` and SQLite."""
        slug = slugify(theme_slug)
        theme_path = paths.themes_dir / f"{slug}.md"
        if theme_path.exists():
            card = read_theme_card(theme_path)
            card.theme = slug
        else:
            card = ThemeCard(
                theme=slug,
                aliases=[slug],
                method_md=(
                    f"1. Review prerequisites and known errors for `{slug}` before making edits.\n"
                    f"2. Validate changes with targeted checks."
                ),
            )

        now = utc_now_iso()
        clean_sig = _one_line(signature, 220) or "execution-error"
        norm_sig = _normalize_signature(clean_sig)
        matched: ThemeError | None = None
        for err in card.errors:
            # Equality on the normalised signature: a substring test merged unrelated errors
            # (any "AssertionError: ..." matched a bare "AssertionError").
            if err.signature.strip() and _normalize_signature(err.signature) == norm_sig:
                matched = err
                break

        count_key = (slug, norm_sig)
        first_sighting_this_turn = count_key not in self._counted
        self._counted.add(count_key)
        if matched is not None:
            if first_sighting_this_turn:
                matched.occurrences += 1
            matched.last_seen = now
            if matched.status == "open" and context_detail.strip():
                matched.cause = _one_line(context_detail, 220)
            target_err = matched
        else:
            code = _next_error_code(slug, card.errors)
            target_err = ThemeError(
                code=code,
                title=(_one_line(title, 90) or f"Error: {clean_sig[:60]}"),
                status="open",
                occurrences=1,
                last_seen=now,
                signature=clean_sig,
                cause=_one_line(context_detail, 220) or "Encountered during execution.",
                fix="Pending resolution.",
                prevention="Inspect root cause before retrying.",
            )
            card.errors.append(target_err)

        card.updated_at = now
        write_theme_card(theme_path, card)
        db.upsert_theme_card(card, f".spider/themes/{slug}.md")
        return target_err

    def record_or_update_error(
        self,
        paths: SpiderPaths,
        db: SpiderDB,
        theme_slug: str,
        title: str,
        signature: str,
        cause: str,
        fix: str,
        prevention: str,
        critical: bool = False,
        auto_promote_threshold: int = 2,
        match_code: str | None = None,
        distilled: bool = True,
    ) -> tuple[ThemeError, bool]:
        """Create or update a thematic error; promote its rule when it recurs across turns.

        `match_code` points at the open error being resolved. `distilled=False` marks a generic
        fallback text, which is never promoted: a rule nobody wrote is noise in every later prompt.
        """
        title, cause = _one_line(title, 90), _one_line(cause, 240)
        fix, prevention = _one_line(fix, 240), _one_line(prevention, 240)
        signature = _one_line(signature, 220)
        slug = slugify(theme_slug)
        theme_path = paths.themes_dir / f"{slug}.md"
        if theme_path.exists():
            card = read_theme_card(theme_path)
            card.theme = slug
        else:
            card = ThemeCard(
                theme=slug,
                aliases=[slug],
                method_md=(
                    f"1. Review prerequisites and known errors for `{slug}` before making edits.\n"
                    f"2. Validate changes with targeted checks."
                ),
            )

        now = utc_now_iso()
        norm_sig = _normalize_signature(signature) if signature else ""
        norm_title = title.strip().lower()
        matched: ThemeError | None = None

        for err in card.errors:
            if match_code:
                if err.code == match_code:
                    matched = err
                    break
                continue
            etitle = err.title.strip().lower()
            if (norm_sig and err.signature.strip() and _normalize_signature(err.signature) == norm_sig) or (
                norm_title and etitle == norm_title
            ):
                matched = err
                break

        promoted = False
        if matched is not None:
            # Occurrences are counted where the failure is seen (`record_open_error`), once per turn.
            matched.last_seen = now
            if title.strip():
                matched.title = title.strip()
            if fix.strip():
                matched.fix = fix.strip()
                if matched.status == "open":
                    matched.status = "resolved"
            if cause.strip():
                matched.cause = cause.strip()
            if prevention.strip():
                matched.prevention = prevention.strip()
            target_err = matched
        else:
            code = _next_error_code(slug, card.errors)
            target_err = ThemeError(
                code=code,
                title=title.strip() or "Resolved error",
                status="resolved" if fix.strip() else "active",
                occurrences=1,
                last_seen=now,
                signature=signature.strip(),
                cause=cause.strip(),
                fix=fix.strip(),
                prevention=prevention.strip(),
            )
            card.errors.append(target_err)

        if distilled and (target_err.occurrences >= auto_promote_threshold or critical):
            if target_err.prevention.strip():
                card.method_md = _append_prevention_to_method(
                    card.method_md, target_err.prevention, target_err.code
                )
                target_err.status = "promoted"
                promoted = True

        card.updated_at = now
        write_theme_card(theme_path, card)
        db.upsert_theme_card(card, f".spider/themes/{slug}.md")
        return target_err, promoted

    def promote_error_rule(
        self,
        paths: SpiderPaths,
        db: SpiderDB,
        theme_slug: str,
        code: str,
    ) -> ThemeError | None:
        """Manually promote an error's prevention rule into its theme working method."""
        slug = slugify(theme_slug)
        theme_path = paths.themes_dir / f"{slug}.md"
        if not theme_path.exists():
            return None
        card = read_theme_card(theme_path)
        target: ThemeError | None = None
        for err in card.errors:
            if err.code.lower() == code.strip().lower():
                target = err
                break
        if target is None:
            return None
        rule = target.prevention.strip() or target.fix.strip()
        if rule:
            card.method_md = _append_prevention_to_method(card.method_md, rule, target.code)
        target.status = "promoted"
        card.updated_at = utc_now_iso()
        write_theme_card(theme_path, card)
        db.upsert_theme_card(card, f".spider/themes/{slug}.md")
        return target

    def auto_learn_from_resolution(
        self,
        paths: SpiderPaths,
        db: SpiderDB,
        provider: LLMProvider | None,
        open_error: dict[str, Any],
        resolution_context: str,
        active_themes: list[str],
        auto_promote_threshold: int = 2,
        trust_model_critical: bool = False,
    ) -> tuple[ThemeError | None, bool, int, int]:
        """Distill a resolved error into its thematic node using AI (with deterministic fallback)."""
        raw_err = str(open_error.get("output") or "")
        failed_cmd = str(open_error.get("command") or "").strip()
        sig_fallback = extract_error_signature(raw_err) or failed_cmd or "error"
        default_theme = active_themes[0] if active_themes else "general"

        open_code = str(open_error.get("code") or "") or None
        open_theme = str(open_error.get("theme") or "") or None
        if provider is None:
            short_sig = sig_fallback[:65]
            err, promoted = self.record_or_update_error(
                paths=paths,
                db=db,
                theme_slug=open_theme or default_theme,
                title=f"Fixed: {short_sig}" if len(short_sig) <= 58 else short_sig,
                signature=sig_fallback,
                cause=(
                    f"Command `{failed_cmd}` failed with `{sig_fallback[:120]}`."
                    if failed_cmd
                    else f"Execution failed with `{sig_fallback[:120]}`."
                ),
                fix=resolution_context[:200] or "Applied edit and command passed.",
                prevention="Verify this case with tests before finishing.",
                critical=False,
                auto_promote_threshold=auto_promote_threshold,
                match_code=open_code,
                distilled=False,
            )
            return err, promoted, 0, 0

        prompt = (
            "An error encountered during execution has just been resolved. "
            "Output ONLY a valid JSON object to record it under the appropriate theme node:\n"
            '- "theme": kebab-case slug (prefer one of the active themes when relevant)\n'
            '- "title": short title (<= 70 chars)\n'
            '- "signature": exact error pattern/line\n'
            '- "cause": concise root cause\n'
            '- "fix": applied fix\n'
            '- "prevention": short preventive rule to follow in the future\n'
            '- "critical": boolean\n\n'
            f"Active themes: {json.dumps(active_themes, ensure_ascii=False)}\n"
            f"Failed command: {open_error.get('command', '')}\n"
            f"Error output:\n{raw_err[:1200]}\n"
            f"Resolution context:\n{resolution_context[:1200]}"
        )
        messages = [
            {
                "role": "system",
                "content": "You extract concise technical lessons per theme. JSON only.",
            },
            {"role": "user", "content": prompt},
        ]
        t_in = 0
        t_out = 0
        parsed: dict[str, Any] | None = None
        try:
            resp = provider.chat(messages, json_mode=True, temperature=0.1)
            t_in, t_out = resp.tokens_in, resp.tokens_out
            parsed = extract_json_object(resp.content)
        except LLMProviderError:
            parsed = None

        if not parsed:
            err, promoted = self.record_or_update_error(
                paths=paths,
                db=db,
                theme_slug=open_theme or default_theme,
                title=f"Fixed error: {sig_fallback[:60]}",
                signature=sig_fallback,
                cause="Error detected during execution.",
                fix=resolution_context[:200] or "Verified fix.",
                prevention="Check this condition before re-running.",
                critical=False,
                auto_promote_threshold=auto_promote_threshold,
                match_code=open_code,
                distilled=False,
            )
            return err, promoted, t_in, t_out

        err, promoted = self.record_or_update_error(
            paths=paths,
            db=db,
            theme_slug=str(open_theme or parsed.get("theme") or default_theme),
            title=str(parsed.get("title") or f"Error: {sig_fallback[:50]}"),
            signature=str(parsed.get("signature") or sig_fallback),
            cause=str(parsed.get("cause") or "Root cause identified."),
            fix=str(parsed.get("fix") or "Verified fix."),
            prevention=str(parsed.get("prevention") or ""),
            # The model's own `critical` flag must not put its rule into every later prompt after a
            # single incident: by default a rule is promoted by recurrence or by `spider theme promote`.
            critical=bool(parsed.get("critical", False)) and trust_model_critical,
            auto_promote_threshold=auto_promote_threshold,
            match_code=open_code,
            distilled=True,
        )
        return err, promoted, t_in, t_out


@dataclass(slots=True)
class GlobalCompactResult:
    """Result of a global compaction cycle."""

    project_before_tokens: int
    project_after_tokens: int
    backup_file: str
    kept_turn_numbers: list[int] = field(default_factory=list)
    active_memory_block: str = ""
    tokens_in: int = 0
    tokens_out: int = 0


_INLINE_PLAN_RE = re.compile(
    r"<spider_plan>(.*?)</spider_plan>", re.IGNORECASE | re.DOTALL
)
_INLINE_PAIR_RE = re.compile(
    r"<spider_pair>(.*?)</spider_pair>", re.IGNORECASE | re.DOTALL
)
_INLINE_SUMMARY_RE = re.compile(
    r"<spider_summary>(.*?)</spider_summary>", re.IGNORECASE | re.DOTALL
)
_NEXT_STEP_RE = re.compile(
    r"<spider_next>(.*?)</spider_next>", re.IGNORECASE | re.DOTALL
)
_EXPLICIT_CONST_RE = re.compile(
    r"\b([A-Z][A-Z0-9_]{2,})\s*=\s*([\"'][^\"']{1,80}[\"']|\d+(?:\.\d+)?)\b"
)
_EMPTY_PAIR_VALUES = {"none", "n/a", "na", "null", "-", "done", "completed", "(none)"}

NEXT_STEP_INSTRUCTION = (
    "[Next-step tracking] State immediate next action inside `<spider_next>...</spider_next>` when multi-step."
)

INLINE_PAIR_INSTRUCTION = (
    "[When finished — ONLY after all required tool calls succeed] "
    "Give a concise answer; you may end with `<spider_pair>` (`?:`, `=:`, `+:`, `-:`, `!:`, `x:`)."
)
INLINE_SUMMARY_INSTRUCTION = INLINE_PAIR_INSTRUCTION


def extract_inline_plan(text: str) -> tuple[str, dict[str, Any] | None]:
    """Extract `<spider_plan>1. ... | verify: cmd</spider_plan>` at 0 extra LLM calls."""
    if not text:
        return text, None
    matches = list(_INLINE_PLAN_RE.finditer(text))
    if not matches:
        return text.strip(), None

    block = matches[-1].group(1).strip()
    clean = _INLINE_PLAN_RE.sub("", text).strip()

    verify_cmd = ""
    raw_chunks = [c.strip() for part in block.splitlines() for c in part.split("|")]
    steps: list[str] = []
    for chunk in raw_chunks:
        if not chunk:
            continue
        vm = re.match(r"^(?:verify_command|verify)\s*:\s*(.+)$", chunk, re.IGNORECASE)
        if vm:
            verify_cmd = vm.group(1).strip().strip("`")
            continue
        step_txt = re.sub(r"^(?:\d+[.)]|[-*])\s*", "", chunk).strip()
        if step_txt:
            steps.append(step_txt[:160])

    if not steps:
        return clean, None
    return clean, {"steps": steps[:6], "verify_command": verify_cmd}


def extract_next_step(text: str) -> tuple[str, str | None]:
    """Cut `<spider_next>...</spider_next>` from text so the harness can reinject it cleanly."""
    if not text:
        return text, None
    matches = list(_NEXT_STEP_RE.finditer(text))
    if not matches:
        return text.strip(), None
    next_step: str | None = None
    for m in reversed(matches):
        cand = " ".join(m.group(1).split()).strip()
        if cand:
            next_step = cand[:200]
            break
    clean = _NEXT_STEP_RE.sub("", text).strip()
    return clean, next_step


def _parse_pair_block(block: str) -> dict[str, Any] | None:
    req = ""
    criteria: list[str] = []
    done_parts: list[str] = []
    rem_parts: list[str] = []
    proj_updates: list[str] = []
    blockers: list[str] = []

    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("?:"):
            val = line[2:].strip()
            if val:
                req = val
        elif line.startswith("=:"):
            raw_c = line[2:].strip()
            for item in raw_c.split(";"):
                c = item.strip()
                if c and c.lower() not in _EMPTY_PAIR_VALUES and c not in criteria:
                    criteria.append(c)
        elif line.startswith("+:"):
            val = line[2:].strip()
            if val:
                done_parts.append(val)
        elif line.startswith("-:"):
            val = line[2:].strip()
            if val and val.lower() not in _EMPTY_PAIR_VALUES:
                rem_parts.append(val)
        elif line.startswith("!:"):
            val = line[2:].strip()
            if val and val.lower() not in _EMPTY_PAIR_VALUES and val not in proj_updates:
                proj_updates.append(val)
        elif line.startswith(("x:", "X:")):
            val = line[2:].strip()
            if val and val.lower() not in _EMPTY_PAIR_VALUES and val not in blockers:
                blockers.append(val)

    if not any([req, criteria, done_parts, rem_parts, proj_updates, blockers]):
        return None
    return {
        "request_summary": req,
        "criteria": criteria[:5],
        "done_summary": "; ".join(done_parts),
        "remaining": "; ".join(rem_parts),
        "project_updates": proj_updates[:4],
        "blockers": blockers[:4],
    }


def extract_inline_pair(reply: str) -> tuple[str, dict[str, Any] | None]:
    """Extract `<spider_pair>` (or legacy `<spider_summary>`) from the AI final reply with 0 extra LLM calls."""
    if not reply:
        return reply, None

    pair_matches = list(_INLINE_PAIR_RE.finditer(reply))
    if pair_matches:
        parsed = _parse_pair_block(pair_matches[-1].group(1))
        clean = _INLINE_PAIR_RE.sub("", reply).strip()
        return clean, parsed

    sum_matches = list(_INLINE_SUMMARY_RE.finditer(reply))
    if sum_matches:
        raw_obj = extract_json_object(sum_matches[-1].group(1))
        clean = _INLINE_SUMMARY_RE.sub("", reply).strip()
        if not raw_obj:
            return clean, None
        rem_raw = str(raw_obj.get("remaining") or "").strip()
        rem_val = "" if rem_raw.lower() in _EMPTY_PAIR_VALUES else rem_raw
        raw_blk = raw_obj.get("blockers")
        blockers = (
            [
                str(b).strip()
                for b in raw_blk
                if str(b).strip() and str(b).strip().lower() not in _EMPTY_PAIR_VALUES
            ][:4]
            if isinstance(raw_blk, list)
            else []
        )
        normalized = {
            "request_summary": str(raw_obj.get("request_summary") or "").strip(),
            "criteria": [str(c).strip() for c in (raw_obj.get("criteria") or []) if str(c).strip()][:5]
            if isinstance(raw_obj.get("criteria"), list)
            else [],
            "done_summary": str(raw_obj.get("done_summary") or "").strip(),
            "remaining": rem_val,
            "project_updates": [
                str(p).strip() for p in (raw_obj.get("project_updates") or []) if str(p).strip()
            ][:4]
            if isinstance(raw_obj.get("project_updates"), list)
            else [],
            "blockers": blockers,
        }
        return clean, normalized

    return reply.strip(), None


extract_inline_summary = extract_inline_pair


_SECRET_NAME_RE = re.compile(r"(KEY|TOKEN|SECRET|PASS|PWD|PIN|CREDENTIAL|AUTH)", re.IGNORECASE)


def _extract_explicit_project_facts(user_request: str) -> list[str]:
    facts: list[str] = []
    for m in _EXPLICIT_CONST_RE.finditer(user_request):
        if _SECRET_NAME_RE.search(m.group(1)):
            continue  # never copy something that looks like a credential into a file meant for git
        facts.append(f"Project constant: {m.group(1)} = {m.group(2)}")
    return facts[:3]


def _merge_project_updates(existing_md: str, updates: list[str]) -> str:
    clean_updates = [u.strip().lstrip("- ").strip() for u in updates if u.strip()]
    if not clean_updates:
        return existing_md

    base = existing_md.strip() if existing_md.strip() else DEFAULT_PROJECT_TEMPLATE.strip()
    existing_lower = base.lower()
    new_bullets = [f"- {u}" for u in clean_updates if u.lower() not in existing_lower]
    if not new_bullets:
        return base + "\n"

    placeholder = "- (Automatically updated across turns)"
    if placeholder in base:
        base = base.replace(placeholder, "\n".join(new_bullets), 1)
        return base + "\n"

    if "## Current State" in base:
        head, tail = base.split("## Current State", 1)
        return head.rstrip() + "\n" + "\n".join(new_bullets) + "\n\n## Current State" + tail + "\n"

    return base + "\n\n## Project Facts\n\n" + "\n".join(new_bullets) + "\n"


_BOILERPLATE_PROJECT_LINES = {
    "_this file stores only durable information essential to the project._",
    "- (automatically updated across turns)",
    "- (technical constraints, conventions, validated decisions)",
    "- harness initialized.",
}


def _compact_project_md_for_prompt(project_md: str) -> str:
    """Strip empty template placeholders from PROJECT.md when injecting into prompts."""
    title = "# Project Memory"
    sections: list[tuple[str, list[str]]] = []
    cur_heading: str | None = None
    cur_lines: list[str] = []

    for raw in project_md.splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.lower() in _BOILERPLATE_PROJECT_LINES:
            continue
        if s.startswith("# ") and not s.startswith("## "):
            title = s
            continue
        if s.startswith("## "):
            if cur_heading is not None and cur_lines:
                sections.append((cur_heading, cur_lines))
            cur_heading = s
            cur_lines = []
            continue
        if cur_heading is None:
            cur_heading = "## Facts"
        cur_lines.append(raw.rstrip())

    if cur_heading is not None and cur_lines:
        sections.append((cur_heading, cur_lines))

    if not sections:
        return f"{title}\n- (empty)"

    out = [title]
    for heading, body_lines in sections:
        out.append("")
        out.append(heading)
        out.extend(body_lines)
    return "\n".join(out)


class CompactionManager:
    """Handles per-turn pair summaries, detailed log archiving, PROJECT.md, and global compaction."""

    def save_turn_detailed_log(
        self,
        paths: SpiderPaths,
        turn_number: int,
        user_request: str,
        trace_events: list[dict[str, Any]],
        final_reply: str,
        extra_env_vars: tuple[str, ...] = (),
    ) -> str:
        """Write full scrubbed execution trace to `.spider/logs/turn-NNNN.log.md`."""
        paths.logs_dir.mkdir(parents=True, exist_ok=True)
        filename = f"turn-{turn_number:04d}.log.md"
        log_path = paths.logs_dir / filename

        lines: list[str] = [
            f"# Detailed Log — Turn {turn_number:04d}",
            f"- Timestamp: {utc_now_iso()}",
            "",
            "## User Request",
            scrub_secrets(user_request, extra_env_vars=extra_env_vars),
            "",
            "## Execution Trace",
        ]
        if not trace_events:
            lines.append("_No tool calls recorded in this turn._")
        else:
            for idx, ev in enumerate(trace_events, start=1):
                kind = ev.get("type", "event")
                lines.append(f"### Step {idx} — {kind}")
                if "tool" in ev:
                    lines.append(f"- Tool: `{ev['tool']}`")
                if "call_uuid" in ev:
                    lines.append(f"- UUID: `{ev['call_uuid']}`")
                if "launched" in ev:
                    lines.append(f"- Launched: `{ev['launched']}`")
                if "status" in ev:
                    lines.append(f"- Status: `{ev['status']}`")
                if ev.get("duplicate_of_uuid"):
                    lines.append(f"- Duplicate of UUID: `{ev['duplicate_of_uuid']}`")
                if "args" in ev:
                    args_str = scrub_secrets(
                        json.dumps(ev["args"], ensure_ascii=False), extra_env_vars=extra_env_vars
                    )
                    lines.append(f"- Arguments: `{args_str}`")
                if "output" in ev:
                    out_str = scrub_secrets(str(ev["output"]), extra_env_vars=extra_env_vars)
                    lines.extend(["```text", out_str, "```"])
                lines.append("")

        lines.extend(
            [
                "## Final Response",
                scrub_secrets(final_reply, extra_env_vars=extra_env_vars),
                "",
            ]
        )
        log_path.write_text("\n".join(lines), encoding="utf-8")
        return f".spider/logs/{filename}"

    def finalize_turn(
        self,
        paths: SpiderPaths,
        db: SpiderDB,
        provider: LLMProvider | None,
        turn_number: int,
        user_request: str,
        trace_events: list[dict[str, Any]],
        final_reply: str,
        files_touched: list[str],
        active_themes: list[str],
        tokens_in: int,
        tokens_out: int,
        tokens_saved_est: int,
        extra_env_vars: tuple[str, ...] = (),
        inline_summary: dict[str, Any] | None = None,
    ) -> tuple[TurnSummaryCard, int, int]:
        """Archive detailed log, write compact pair summary from inline reply (0 extra LLM calls), and update PROJECT.md."""
        _ = provider
        log_rel = self.save_turn_detailed_log(
            paths=paths,
            turn_number=turn_number,
            user_request=user_request,
            trace_events=trace_events,
            final_reply=final_reply,
            extra_env_vars=extra_env_vars,
        )

        parsed = inline_summary
        explicit_facts = _extract_explicit_project_facts(user_request)

        def _safe(text: str) -> str:
            # Summaries are written to disk and re-injected in later prompts: scrub them like the logs.
            return scrub_secrets(text, extra_env_vars=extra_env_vars)

        if parsed:
            req_sum = str(parsed.get("request_summary") or user_request[:140]).strip()
            raw_crit = parsed.get("criteria")
            criteria = (
                [str(c).strip() for c in raw_crit if str(c).strip()][:5]
                if isinstance(raw_crit, list)
                else []
            )
            done_sum = str(parsed.get("done_summary") or final_reply[:200]).strip()
            remaining = str(parsed.get("remaining") or "").strip()
            raw_blk = parsed.get("blockers")
            blockers = (
                [str(b).strip() for b in raw_blk if str(b).strip()][:4]
                if isinstance(raw_blk, list)
                else []
            )
            raw_proj = parsed.get("project_updates")
            proj_updates = (
                [str(p).strip() for p in raw_proj if str(p).strip()][:4]
                if isinstance(raw_proj, list)
                else []
            )
            for fact in explicit_facts:
                if fact not in proj_updates:
                    proj_updates.append(fact)
        else:
            req_sum = user_request.strip().replace("\n", " ")[:160]
            criteria = []
            done_sum = (final_reply.strip().replace("\n", " ") or "Execution completed.")[:200]
            remaining = ""
            blockers = []
            proj_updates = explicit_facts

        if proj_updates:
            current_proj = read_project_file(paths.project_file)
            merged_proj = _merge_project_updates(current_proj, proj_updates)
            write_project_file(paths.project_file, merged_proj)

        card = TurnSummaryCard(
            turn_number=turn_number,
            created_at=utc_now_iso(),
            log_file=log_rel,
            themes=sorted(set(active_themes)),
            files_touched=sorted(set(files_touched)),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            tokens_saved_est=tokens_saved_est,
            request_summary=_safe(req_sum),
            criteria=[_safe(c) for c in criteria],
            done_summary=_safe(done_sum),
            remaining=_safe(remaining),
            blockers=[_safe(b) for b in blockers],
        )
        # Kept verbatim (bounded) so the next turn can refer to "option 2" or "that function".
        db.set_state("last_reply", _safe(final_reply.strip()))
        sum_filename = f"turn-{turn_number:04d}.summary.md"
        write_turn_summary_card(paths.turns_dir / sum_filename, card)
        db.upsert_turn(card, f".spider/turns/{sum_filename}")
        return card, 0, 0

    def build_session_memory_block(
        self,
        paths: SpiderPaths,
        db: SpiderDB,
        keep_last: int = 3,
        last_reply_chars: int = 0,
    ) -> str:
        """Return active memory: compacted `PROJECT.md`, the last `keep_last` turn summaries and,
        when `last_reply_chars` > 0, the previous reply verbatim (cut to that size)."""
        project_md = _compact_project_md_for_prompt(read_project_file(paths.project_file).strip())
        recent = db.get_recent_turns(limit=keep_last)

        parts: list[str] = [project_md, "", f"## Last {keep_last} Exchange Summaries"]
        if not recent:
            parts.append("_No previous exchanges._")
        else:
            for row in recent:
                criteria = json.loads(row["criteria_json"])
                blockers = json.loads(row.get("blockers_json") or "[]")
                rem = str(row.get("remaining") or "").strip()
                parts.append(f"[T{int(row['turn_number']):04d}] log=`{row['log_file']}`")
                parts.append(f"?: {row['request_summary']}")
                if criteria:
                    parts.append(f"=: {'; '.join(str(c) for c in criteria)}")
                parts.append(f"+: {row['done_summary']}")
                if rem:
                    parts.append(f"-: {rem}")
                if blockers:
                    parts.append(f"x: {'; '.join(str(b) for b in blockers)}")
        queued = (db.get_state("next_step") or "").strip()
        if queued and queued.lower() not in {"none", "done", "completed"}:
            parts.extend(["", "## Queued Next Action", f"- {queued}"])
        last_reply = (db.get_state("last_reply") or "").strip() if last_reply_chars > 0 else ""
        if last_reply:
            cut = last_reply[:last_reply_chars]
            suffix = " [...]" if len(last_reply) > last_reply_chars else ""
            parts.extend(["", "## Previous Reply (verbatim)", cut + suffix])
        return "\n".join(parts).strip()

    def global_compact(
        self,
        paths: SpiderPaths,
        db: SpiderDB,
        provider: LLMProvider | None,
        keep_last: int = 3,
        min_llm_tokens: int = 0,
    ) -> GlobalCompactResult:
        """Prune obsolete parts from `PROJECT.md` and reset active context to PROJECT.md + last 3 summaries."""
        current_proj = read_project_file(paths.project_file)
        before_tokens = estimate_tokens(current_proj)

        paths.logs_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup_name = f"project-pre-compact-{stamp}.md"
        (paths.logs_dir / backup_name).write_text(current_proj, encoding="utf-8")

        recent = db.get_recent_turns(limit=keep_last)
        kept_nums = [int(r["turn_number"]) for r in recent]
        t_in = 0
        t_out = 0

        if provider is not None and before_tokens >= min_llm_tokens:
            recent_digest = "\n".join(
                f"- Turn {int(r['turn_number']):04d}: {r['request_summary']} -> {r['done_summary']}"
                for r in recent
            )
            prompt = (
                "Perform a GLOBAL COMPACTION of `PROJECT.md`.\n"
                "Strict rules:\n"
                "1. REMOVE everything obsolete, temporary, redundant, or unnecessary for the project.\n"
                "2. KEEP ONLY essential, durable project information "
                "(goal, architecture, validated decisions, constraints, current state).\n"
                "3. Output ONLY valid JSON: "
                '{"compacted_project_md": "...complete pruned markdown..."}\n\n'
                f"Current PROJECT.md:\n{current_proj}\n\n"
                f"Recent exchanges:\n{recent_digest}"
            )
            try:
                resp = provider.chat(
                    [
                        {
                            "role": "system",
                            "content": "You prune project memory to keep only essentials. JSON only.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                    json_mode=True,
                    temperature=0.1,
                )
                t_in, t_out = resp.tokens_in, resp.tokens_out
                parsed = extract_json_object(resp.content)
                if parsed and isinstance(parsed.get("compacted_project_md"), str):
                    compacted = parsed["compacted_project_md"].strip()
                    # Guard rails: a model asked to "remove what is obsolete" must not erase the memory.
                    pinned = [ln.strip() for ln in current_proj.splitlines() if "<!-- pin -->" in ln]
                    too_short = len(compacted) < 0.3 * len(current_proj.strip())
                    lost_pin = any(pin not in compacted for pin in pinned)
                    if compacted and not too_short and not lost_pin:
                        write_project_file(paths.project_file, compacted)
            except LLMProviderError:
                pass
        else:
            seen_lines: set[str] = set()
            pruned: list[str] = []
            for line in current_proj.splitlines():
                stripped = line.strip()
                if stripped.lower() in _BOILERPLATE_PROJECT_LINES:
                    continue
                if stripped.startswith("- "):
                    key = stripped.lower()
                    if key in seen_lines:
                        continue
                    seen_lines.add(key)
                pruned.append(line)
            write_project_file(paths.project_file, "\n".join(pruned).strip() + "\n")

        if kept_nums:
            db.mark_turns_compacted(min(kept_nums))

        after_proj = read_project_file(paths.project_file)
        active_block = self.build_session_memory_block(paths, db, keep_last=keep_last)

        return GlobalCompactResult(
            project_before_tokens=before_tokens,
            project_after_tokens=estimate_tokens(after_proj),
            backup_file=f".spider/logs/{backup_name}",
            kept_turn_numbers=kept_nums,
            active_memory_block=active_block,
            tokens_in=t_in,
            tokens_out=t_out,
        )
