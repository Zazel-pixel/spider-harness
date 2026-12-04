"""Token estimation, bounded output truncation, and paginated run-file reader."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from .config import scrub_secrets


def estimate_tokens(text: str) -> int:
    """Fast deterministic token approximation (~4 chars per token)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _sanitize_label(label: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", label.strip()).strip("-")
    return cleaned[:48] or "output"


def truncate_to_budget(
    text: str,
    max_tokens: int,
    runs_dir: Path | None = None,
    label: str = "output",
    extra_env_vars: tuple[str, ...] = (),
) -> tuple[str, str | None]:
    """Return bounded text; offload oversized payloads to `runs_dir` with pagination hint."""
    clean = scrub_secrets(text, extra_env_vars=extra_env_vars)
    if max_tokens <= 0 or estimate_tokens(clean) <= max_tokens:
        return clean, None

    saved_name: str | None = None
    lines = clean.splitlines()
    total_lines = len(lines)
    total_tokens = estimate_tokens(clean)

    if runs_dir is not None:
        runs_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        saved_name = f"{stamp}-{_sanitize_label(label)}.txt"
        (runs_dir / saved_name).write_text(clean, encoding="utf-8")

    body_budget_chars = max(160, (max_tokens - 60) * 4)
    head_chars = int(body_budget_chars * 0.68)
    tail_chars = body_budget_chars - head_chars

    if total_lines >= 6:
        head_lines: list[str] = []
        used = 0
        for line in lines:
            cost = len(line) + 1
            if used + cost > head_chars and head_lines:
                break
            head_lines.append(line)
            used += cost

        tail_lines: list[str] = []
        used_tail = 0
        for line in reversed(lines[len(head_lines) :]):
            cost = len(line) + 1
            if used_tail + cost > tail_chars and tail_lines:
                break
            tail_lines.append(line)
            used_tail += cost
        tail_lines.reverse()

        omitted = max(0, total_lines - len(head_lines) - len(tail_lines))
        preview_parts = ["\n".join(head_lines)]
        if omitted > 0:
            preview_parts.append(f"... [{omitted} lines omitted / ~{total_tokens} tokens total] ...")
        if tail_lines:
            preview_parts.append("\n".join(tail_lines))
        preview = "\n".join(preview_parts)
    else:
        preview = clean[:head_chars] + "\n... [truncated] ...\n" + clean[-tail_chars:]

    if saved_name:
        pointer = (
            f"\n[Full output saved to .spider/runs/{saved_name} "
            f"({total_lines} lines, ~{total_tokens} tokens). "
            f"Read a slice: `spider read-run {saved_name} --lines 1-80`]"
        )
    else:
        pointer = f"\n[Output truncated ({total_lines} lines, ~{total_tokens} tokens)]"

    return preview + pointer, saved_name


def read_run_slice(
    runs_dir: Path,
    filename: str,
    start_line: int = 1,
    end_line: int = 80,
) -> str:
    """Safely read a 1-based inclusive line slice from a saved file in `.spider/runs/`."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise ValueError(f"Invalid filename: {filename!r}")
    base = runs_dir.resolve()
    target = (base / filename).resolve()
    if target.parent != base:
        raise ValueError(f"Path outside .spider/runs/ is forbidden: {filename!r}")
    if not target.exists():
        raise FileNotFoundError(f"File not found in .spider/runs/: {filename}")

    start = max(1, start_line)
    end = max(start, end_line)
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(lines)
    if start > total:
        return f"[{filename}: {total} total lines; range {start}-{end} out of bounds]"

    selected = lines[start - 1 : end]
    numbered = [f"{idx}: {line}" for idx, line in enumerate(selected, start=start)]
    header = f"[{filename} — lines {start}-{min(end, total)} / {total}]"
    return header + "\n" + "\n".join(numbered)
