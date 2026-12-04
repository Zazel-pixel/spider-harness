"""Markdown frontmatter cards for files, themes, turn summaries, and PROJECT.md."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import norm_rel


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(value: str) -> str:
    """Normalize a theme or identifier into a kebab-case ASCII-safe slug."""
    normalized = unicodedata.normalize("NFKD", value.strip().lower())
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-z0-9]+", "-", ascii_only).strip("-")
    return cleaned or "general"


def encode_keyword_filename(rel_path: str) -> str:
    """Collision-safe, NAME_MAX-safe filename in `.spider/files/` for a relative POSIX source path."""
    norm = norm_rel(rel_path)
    base = norm.replace("/", "__")
    candidate = f"{base}__{hashlib.sha256(norm.encode('utf-8')).hexdigest()[:6]}.md" if "__" in norm else f"{base}.md"
    if len(candidate.encode("utf-8")) <= 180:
        return candidate
    digest16 = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
    # Trim on valid UTF-8 byte boundary so deeply nested/long repo filenames never hit ENAMETOOLONG (Errno 36).
    prefix = base.encode("utf-8")[:150].decode("utf-8", errors="ignore").rstrip("_.-") or "file"
    return f"{prefix}__{digest16}.md"


def _needs_yaml_quotes(s: str) -> bool:
    if not s:
        return True
    if s != s.strip():
        return True
    if any(ch in s for ch in (":", "#", '"', "'", "\n", "\r", "[", "]", "{", "}", ",")):
        return True
    if s.lower() in {"true", "false", "null", "none", "~"}:
        return True
    if s[0] in ("-", "?", "*", "&", "!", "|", ">", "@", "`"):
        return True
    return False


def _yaml_scalar_dump(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    if _needs_yaml_quotes(text):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'
    return text


def _yaml_scalar_parse(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return ""
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        quote = s[0]
        inner = s[1:-1]
        if quote == '"':
            # Single pass: chained .replace() calls corrupt a literal backslash followed by `n` or `t`.
            inner = re.sub(
                r'\\(["\\nt])',
                lambda m: {'"': '"', "\\": "\\", "n": "\n", "t": "\t"}[m.group(1)],
                inner,
            )
        else:
            inner = inner.replace("''", "'")
        return inner
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in {"null", "none", "~"}:
        return ""
    if re.fullmatch(r"-?\d+", s):
        try:
            return int(s)
        except ValueError:
            return s
    return s


def _split_inline_list(raw: str) -> list[Any]:
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return []
    items: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    escape = False
    for ch in inner:
        if escape:
            cur.append(ch)
            escape = False
            continue
        if ch == "\\" and quote == '"':
            cur.append(ch)
            escape = True
            continue
        if ch in ('"', "'"):
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
            cur.append(ch)
            continue
        if ch == "," and quote is None:
            items.append("".join(cur).strip())
            cur = []
            continue
        cur.append(ch)
    if cur:
        items.append("".join(cur).strip())
    return [_yaml_scalar_parse(item) for item in items if item != ""]


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse YAML-subset frontmatter and return `(meta, body)`."""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text

    end_idx: int | None = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return {}, text

    fm_lines = [line.rstrip("\r\n") for line in lines[1:end_idx]]
    body = "".join(lines[end_idx + 1 :]).lstrip("\r\n")

    meta: dict[str, Any] = {}
    current_list_key: str | None = None

    for raw_line in fm_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if raw_line.lstrip().startswith("- ") and current_list_key is not None:
            item_raw = raw_line.lstrip()[2:].strip()
            meta[current_list_key].append(_yaml_scalar_parse(item_raw))
            continue

        if ":" in raw_line:
            key, val = raw_line.split(":", 1)
            key = key.strip()
            val_stripped = val.strip()
            current_list_key = None
            if val_stripped == "":
                meta[key] = []
                current_list_key = key
            elif val_stripped.startswith("[") and val_stripped.endswith("]"):
                meta[key] = _split_inline_list(val_stripped)
            else:
                meta[key] = _yaml_scalar_parse(val_stripped)

    return meta, body


def render_frontmatter(meta: dict[str, Any], body: str) -> str:
    """Render metadata dict and Markdown body with YAML-subset frontmatter."""
    lines = ["---"]
    for key, value in meta.items():
        if isinstance(value, list):
            if not value:
                lines.append(f"{key}: []")
            else:
                rendered_items = [_yaml_scalar_dump(v) for v in value]
                inline = "[" + ", ".join(rendered_items) + "]"
                if len(inline) <= 92 and all("\n" not in str(v) for v in value):
                    lines.append(f"{key}: {inline}")
                else:
                    lines.append(f"{key}:")
                    for item in rendered_items:
                        lines.append(f"  - {item}")
        else:
            lines.append(f"{key}: {_yaml_scalar_dump(value)}")
    lines.append("---")
    clean_body = body.strip("\n")
    if clean_body:
        return "\n".join(lines) + "\n\n" + clean_body + "\n"
    return "\n".join(lines) + "\n"


def _as_str_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str) and val.strip():
        return [val.strip()]
    return []


@dataclass(slots=True)
class FileCard:
    """Keyword & relation card linked 1-to-1 with a source file."""

    source: str
    sha256: str
    lang: str
    summary: str
    keyword_origin: str = "ai"  # "ai" or "fallback"
    keywords: list[str] = field(default_factory=list)
    themes: list[str] = field(default_factory=list)
    imports: list[str] = field(default_factory=list)
    updated_at: str = field(default_factory=utc_now_iso)
    notes_md: str = ""


def read_file_card(path: Path) -> FileCard:
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    notes = body.strip()
    if notes.startswith("## Notes"):
        notes = notes.split("\n", 1)[1].strip() if "\n" in notes else ""
    return FileCard(
        source=str(meta.get("source", "")),
        sha256=str(meta.get("sha256", "")),
        lang=str(meta.get("lang", "text")),
        summary=str(meta.get("summary", "")),
        keyword_origin=str(meta.get("keyword_origin", "ai")),
        keywords=_as_str_list(meta.get("keywords")),
        themes=_as_str_list(meta.get("themes")),
        imports=_as_str_list(meta.get("imports")),
        updated_at=str(meta.get("updated_at", utc_now_iso())),
        notes_md=notes,
    )


def write_file_card(path: Path, card: FileCard) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "source": card.source,
        "sha256": card.sha256,
        "lang": card.lang,
        "summary": card.summary,
        "keyword_origin": card.keyword_origin,
        "keywords": card.keywords,
        "themes": card.themes,
        "imports": card.imports,
        "updated_at": card.updated_at or utc_now_iso(),
    }
    body = f"## Notes\n\n{card.notes_md.strip()}" if card.notes_md.strip() else ""
    path.write_text(render_frontmatter(meta, body), encoding="utf-8")
    return path


@dataclass(slots=True)
class ThemeError:
    """An error/fix record belonging to a specific thematic node."""

    code: str
    title: str
    status: str = "active"  # "open" | "active" | "resolved" | "promoted"
    occurrences: int = 1
    last_seen: str = field(default_factory=utc_now_iso)
    signature: str = ""
    cause: str = ""
    fix: str = ""
    prevention: str = ""


@dataclass(slots=True)
class ThemeCard:
    """Thematic node owning its own working method and dedicated error/fix file."""

    theme: str
    aliases: list[str] = field(default_factory=list)
    seed_keywords: list[str] = field(default_factory=list)
    related_themes: list[str] = field(default_factory=list)
    errors_file: str = ""
    updated_at: str = field(default_factory=utc_now_iso)
    method_md: str = ""
    errors: list[ThemeError] = field(default_factory=list)


def theme_error_file_path(theme_path: Path) -> Path:
    """Return the dedicated `.errors.md` sibling file path for a theme card."""
    return theme_path.with_name(f"{theme_path.stem}.errors.md")


_ERR_HEADER_RE = re.compile(r"^###\s+([A-Z0-9_-]+)\s+[—\-–]+\s+(.+)$")


def _parse_theme_errors_section(section_text: str) -> list[ThemeError]:
    errors: list[ThemeError] = []
    current: ThemeError | None = None

    for line in section_text.splitlines():
        header_match = _ERR_HEADER_RE.match(line.strip())
        if header_match:
            if current is not None:
                errors.append(current)
            current = ThemeError(
                code=header_match.group(1).strip(),
                title=header_match.group(2).strip(),
            )
            continue

        if current is None:
            continue

        stripped = line.strip()
        if not stripped.startswith("- "):
            continue

        if "**Status**" in stripped or "**Occurrences**" in stripped:
            st_m = re.search(r"\*\*Status\*\*\s*:\s*([^|]+)", stripped)
            occ_m = re.search(r"\*\*Occurrences\*\*\s*:\s*(\d+)", stripped)
            seen_m = re.search(r"\*\*Last seen\*\*\s*:\s*(.+)$", stripped)
            if st_m:
                current.status = st_m.group(1).strip()
            if occ_m:
                current.occurrences = int(occ_m.group(1))
            if seen_m:
                current.last_seen = seen_m.group(1).strip()
            continue

        field_m = re.match(r"^-\s+\*\*([^*]+)\*\*\s*:\s*(.*)$", stripped)
        if not field_m:
            continue
        label = field_m.group(1).strip().lower()
        val = field_m.group(2).strip()
        if label == "signature":
            if val.startswith("`") and val.endswith("`") and len(val) >= 2:
                val = val[1:-1]
            current.signature = val
        elif label == "cause":
            current.cause = val
        elif label == "fix":
            current.fix = val
        elif label == "prevention":
            current.prevention = val

    if current is not None:
        errors.append(current)
    return errors


def read_theme_card(path: Path) -> ThemeCard:
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    method_lines: list[str] = []
    errors_lines: list[str] = []
    mode: str | None = None

    for line in body.splitlines():
        stripped = line.strip().lower()
        if stripped.startswith("## working method"):
            mode = "method"
            continue
        if stripped.startswith("## errors and fixes"):
            mode = "errors"
            continue
        if mode == "method":
            method_lines.append(line)
        elif mode == "errors":
            errors_lines.append(line)

    method_md = "\n".join(method_lines).strip()
    inline_errors = _parse_theme_errors_section("\n".join(errors_lines))
    err_path = theme_error_file_path(path)
    if err_path.exists():
        _, err_body = parse_frontmatter(err_path.read_text(encoding="utf-8"))
        errors = _parse_theme_errors_section(err_body)
    else:
        errors = inline_errors

    theme_slug = str(meta.get("theme", path.stem))
    default_err_rel = f".spider/themes/{slugify(theme_slug)}.errors.md"
    return ThemeCard(
        theme=theme_slug,
        aliases=_as_str_list(meta.get("aliases")),
        seed_keywords=_as_str_list(meta.get("seed_keywords")),
        related_themes=_as_str_list(meta.get("related_themes")),
        errors_file=str(meta.get("errors_file") or default_err_rel),
        updated_at=str(meta.get("updated_at", utc_now_iso())),
        method_md=method_md,
        errors=errors,
    )


def write_theme_card(path: Path, card: ThemeCard) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    slug = slugify(card.theme or path.stem)
    err_rel = card.errors_file or f".spider/themes/{slug}.errors.md"
    now = card.updated_at or utc_now_iso()
    meta = {
        "theme": card.theme,
        "aliases": card.aliases,
        "seed_keywords": card.seed_keywords,
        "related_themes": card.related_themes,
        "errors_file": err_rel,
        "updated_at": now,
    }
    method_body = card.method_md.strip() or (
        "1. Read linked files and check known errors for this theme before making edits.\n"
        "2. Validate changes with targeted tests or checks."
    )
    path.write_text(
        render_frontmatter(meta, f"## Working Method\n\n{method_body}"),
        encoding="utf-8",
    )

    # Write dedicated per-theme error file `<slug>.errors.md`
    err_path = theme_error_file_path(path)
    err_meta = {"theme": card.theme, "updated_at": now}
    err_parts = ["## Errors and Fixes", ""]
    if not card.errors:
        err_parts.append("_No errors recorded yet._")
    else:
        for err in card.errors:
            sig = f"`{err.signature}`" if err.signature else "`n/a`"
            err_parts.extend(
                [
                    f"### {err.code} — {err.title}",
                    f"- **Status**: {err.status} | **Occurrences**: {err.occurrences} | **Last seen**: {err.last_seen}",
                    f"- **Signature**: {sig}",
                    f"- **Cause**: {err.cause}",
                    f"- **Fix**: {err.fix}",
                    f"- **Prevention**: {err.prevention}",
                    "",
                ]
            )
    err_path.write_text(
        render_frontmatter(err_meta, "\n".join(err_parts).strip()),
        encoding="utf-8",
    )
    return path


@dataclass(slots=True)
class TurnSummaryCard:
    """Compact turn pair summary: request + criteria + done + remaining + blockers + log pointer."""

    turn_number: int
    created_at: str
    log_file: str
    themes: list[str] = field(default_factory=list)
    files_touched: list[str] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_saved_est: int = 0
    request_summary: str = ""
    criteria: list[str] = field(default_factory=list)
    done_summary: str = ""
    remaining: str = ""
    blockers: list[str] = field(default_factory=list)


def write_turn_summary_card(path: Path, card: TurnSummaryCard) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "turn_number": card.turn_number,
        "created_at": card.created_at or utc_now_iso(),
        "log_file": card.log_file,
        "themes": card.themes,
        "files_touched": card.files_touched,
        "tokens_in": card.tokens_in,
        "tokens_out": card.tokens_out,
        "tokens_saved_est": card.tokens_saved_est,
    }
    body_lines = [
        f"## T{card.turn_number:04d}",
        f"?: {card.request_summary.strip()}",
    ]
    clean_crit = [c.strip() for c in card.criteria if c.strip()]
    if clean_crit:
        body_lines.append(f"=: {'; '.join(clean_crit)}")
    body_lines.append(f"+: {card.done_summary.strip()}")
    if card.remaining.strip():
        body_lines.append(f"-: {card.remaining.strip()}")
    for blk in card.blockers:
        if blk.strip():
            body_lines.append(f"x: {blk.strip()}")
    body_lines.append(f"log: `{card.log_file}`")
    path.write_text(render_frontmatter(meta, "\n".join(body_lines)), encoding="utf-8")
    return path


def read_turn_summary_card(path: Path) -> TurnSummaryCard:
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
    req = ""
    done_parts: list[str] = []
    rem_parts: list[str] = []
    criteria: list[str] = []
    blockers: list[str] = []
    in_criteria = False
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("?:"):
            in_criteria = False
            req = s[2:].strip()
        elif s.startswith("=:"):
            in_criteria = False
            raw_c = s[2:].strip()
            criteria = [c.strip() for c in raw_c.split(";") if c.strip()]
        elif s.startswith("+:"):
            in_criteria = False
            val = s[2:].strip()
            if val:
                done_parts.append(val)
        elif s.startswith("-:"):
            in_criteria = False
            val = s[2:].strip()
            if val:
                rem_parts.append(val)
        elif s.startswith("x:"):
            in_criteria = False
            val = s[2:].strip()
            if val:
                blockers.append(val)
        elif s.startswith("log:"):
            in_criteria = False
        elif s.startswith("**Request**:"):
            in_criteria = False
            req = s.split(":", 1)[1].strip()
        elif s.startswith("**Criteria**:"):
            in_criteria = True
        elif s.startswith("**Done**:"):
            in_criteria = False
            val = s.split(":", 1)[1].strip()
            if val:
                done_parts.append(val)
        elif s.startswith("**Detailed logs**:"):
            in_criteria = False
        elif in_criteria and s.startswith("- "):
            item = s[2:].strip()
            if item != "None specified":
                criteria.append(item)

    return TurnSummaryCard(
        turn_number=int(meta.get("turn_number", 0)),
        created_at=str(meta.get("created_at", utc_now_iso())),
        log_file=str(meta.get("log_file", "")),
        themes=_as_str_list(meta.get("themes")),
        files_touched=_as_str_list(meta.get("files_touched")),
        tokens_in=int(meta.get("tokens_in", 0)),
        tokens_out=int(meta.get("tokens_out", 0)),
        tokens_saved_est=int(meta.get("tokens_saved_est", 0)),
        request_summary=req,
        criteria=criteria,
        done_summary="; ".join(done_parts),
        remaining="; ".join(rem_parts),
        blockers=blockers,
    )


DEFAULT_PROJECT_TEMPLATE = """# Project Memory

_This file stores only durable information essential to the project._

## Goal & Architecture

- (Automatically updated across turns)

## Decisions & Constraints

- (Technical constraints, conventions, validated decisions)

## Current State

- Harness initialized.
"""


def read_project_file(path: Path) -> str:
    if not path.exists():
        return DEFAULT_PROJECT_TEMPLATE
    return path.read_text(encoding="utf-8")


def write_project_file(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = content.strip() + "\n"
    path.write_text(clean, encoding="utf-8")
    return path
