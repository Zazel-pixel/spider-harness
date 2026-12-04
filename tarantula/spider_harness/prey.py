"""Tarantula Prey engine: lazy problem decomposition, auto-enveloping & tactical escalation."""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import PreyConfig, PrivacyConfig, SpiderPaths, is_sensitive_path, norm_rel, scrub_secrets
from .db import SpiderDB
from .graph import extract_code_symbols
from .markdown_store import utc_now_iso
from .memory import _normalize_signature, extract_error_signature
from .prey_trace import rank_functions, suspicious_windows, unittest_invocation
from .tokens import estimate_tokens

_PREY_BLOCK_RE = re.compile(r"<tarantula_prey>(.*?)</tarantula_prey>", re.IGNORECASE | re.DOTALL)

# Multi-language frame extractors (`(path, line)` pairs). Every candidate is verified against workspace files.
_FRAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'File\s+"([^"]+)",\s+line\s+(\d+)'),
    re.compile(r"-->\s+([A-Za-z0-9_./\\-]+\.rs):(\d+):\d+"),
    re.compile(r"(?<![A-Za-z0-9_./\\-])([A-Za-z0-9_./\\-]+\.(?:ts|tsx|js|jsx|mjs|mts))\((\d+),\d+\):\s*error"),
    re.compile(r"(?:\(|at\s+)(file://[A-Za-z0-9_./\\-]+\.(?:ts|tsx|js|jsx|mjs|cjs|mts)|[A-Za-z0-9_./\\-]+\.(?:ts|tsx|js|jsx|mjs|cjs|mts)):(\d+):\d+"),
    re.compile(r"(?<![A-Za-z0-9_./\\-])([A-Za-z0-9_./\\-]+\.dart)\s+(\d+):\d+"),
    re.compile(
        r"(?<![A-Za-z0-9_./\\-])([A-Za-z0-9_./\\-]+\.(?:py|go|rs|ts|tsx|js|jsx|mjs|cjs|mts|dart)):(\d+)(?::\d+)?(?::|\b)"
    ),
)

_UNITTEST_FAIL_RE = re.compile(r"^(?:FAIL|ERROR):\s+([A-Za-z_][A-Za-z0-9_]*)\b(?!.*_FailedTest)", re.MULTILINE)
_PYTEST_FAIL_RE = re.compile(r"^FAILED\s+\S+::(?:[A-Za-z0-9_]+::)?([A-Za-z_][A-Za-z0-9_]*)\b", re.MULTILINE)
_GO_FAIL_RE = re.compile(r"^---\s+FAIL:\s+([A-Za-z0-9_/.]+)\b", re.MULTILINE)
_RUST_FAIL_RE = re.compile(r"^test\s+([A-Za-z0-9_:]+)\s+\.\.\.\s+FAILED\b", re.MULTILINE)
_JEST_FAIL_RE = re.compile(r"^\s*[●✕×✖]\s+(.+?)(?:\s+\(\d+(?:\.\d+)?\s*m?s\))?\s*$", re.MULTILINE)
_DART_FAIL_RE = re.compile(r"^\d{2}:\d{2}\s+\+\d+\s+-\d+:\s+(.+?)\s+\[E\]\s*$", re.MULTILINE)

_RAN_UNITTEST_RE = re.compile(r"\bRan\s+(\d+)\s+tests?\b", re.IGNORECASE)
_RAN_PYTEST_SUMMARY_RE = re.compile(r"(\d+)\s+failed(?:,\s*(\d+)\s+passed)?", re.IGNORECASE)
_RAN_PYTEST_COLLECTED_RE = re.compile(r"\bcollected\s+(\d+)\s+items?\b", re.IGNORECASE)
_RAN_CARGO_RE = re.compile(r"test result:.*?(\d+)\s+passed;\s*(\d+)\s+failed", re.IGNORECASE)
_RAN_JEST_RE = re.compile(r"\bTests:\s+(?:(\d+)\s+failed,\s*)?(?:(\d+)\s+passed,\s*)?(\d+)\s+total\b", re.IGNORECASE)
_GO_RUN_RE = re.compile(r"^===\s+RUN\s+", re.MULTILINE)
_RAN_NODE_RE = re.compile(r"^(?:ℹ|#)\s+tests\s+(\d+)\s*$", re.MULTILINE)  # `node --test` (spec and TAP reporters)


_TRAILING_REDIRECT_RE = re.compile(r"(?:\s+(?:\d*>&\d+|&>>?\s*\S+|\d*>>?\s*[^\s|;&]+))+\s*$")


def _cmd_key_norm(command: str) -> str:
    """Same check, same key: spacing and trailing output redirections (`2>&1`, `> out.txt`) do not matter."""
    return _TRAILING_REDIRECT_RE.sub("", " ".join((command or "").split()))


def _is_test_path(rel_path: str) -> bool:
    rel = norm_rel(rel_path).lower()
    if not rel:
        return False
    p = Path(rel)
    name = p.name
    if name.startswith("test_") or name.endswith((
        "_test.py", "_test.go", "_test.dart",
        ".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx",
        ".test.js", ".test.jsx", ".spec.js", ".spec.jsx",
        ".test.mjs", ".spec.mjs", ".test.cjs", ".spec.cjs",
    )):
        return True
    return any(part in {"tests", "test", "__tests__"} for part in p.parts[:-1])


_JEST_IGNORE_HEADERS = frozenset({"console", "test suite failed to run"})


# --- Test-file guard -------------------------------------------------------------------------
# Whatever tool writes (fs, exec, a script), a test file changed during the turn must be visible.
_TEST_GUARD_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".spider", "node_modules", "__pycache__", ".venv", "venv", "env",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", "dist", "build", "target", ".idea", ".vscode",
})
_TEST_GUARD_EXTS = frozenset({".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".go", ".rs", ".dart"})
_TEST_INFRA_NAMES = frozenset({"conftest.py", "pytest.ini", "tox.ini"})
_TEST_INFRA_PREFIXES = ("jest.config.", "vitest.config.")


def is_test_guard_path(rel_path: str) -> bool:
    """Test sources and test-runner files whose change can make a failing check pass without a fix."""
    rel = norm_rel(rel_path)
    if not rel:
        return False
    name = Path(rel).name.lower()
    if name in _TEST_INFRA_NAMES or name.startswith(_TEST_INFRA_PREFIXES):
        return True
    return Path(name).suffix in _TEST_GUARD_EXTS and _is_test_path(rel)


def _hash_guarded_file(fp: Path, max_bytes: int) -> str | None:
    try:
        if not fp.is_file() or fp.is_symlink() or fp.stat().st_size > max_bytes:
            return None
        return hashlib.sha256(fp.read_bytes()).hexdigest()
    except OSError:
        return None


def scan_test_files(
    root: Path,
    *,
    max_files: int = 600,
    max_visited: int = 40_000,
    max_bytes: int = 2_000_000,
) -> tuple[dict[str, str], bool]:
    """Hash guarded test files straight from the filesystem. Returns `(hashes, complete)`.

    `complete` is False when a bound cut the walk short: the listing is then a sample, and a file
    missing from it proves nothing.
    """
    out: dict[str, str] = {}
    visited = 0
    try:
        root_res = root.resolve()
    except OSError:
        return out, False
    stack = [root_res]
    complete = True
    while stack:
        if len(out) >= max_files or visited >= max_visited:
            complete = False
            break
        cur = stack.pop()
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            if visited >= max_visited or len(out) >= max_files:
                complete = False
                break
            visited += 1
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in _TEST_GUARD_SKIP_DIRS:
                        stack.append(Path(entry.path))
                    continue
                low = entry.name.lower()
                if (
                    os.path.splitext(low)[1] not in _TEST_GUARD_EXTS
                    and low not in _TEST_INFRA_NAMES
                    and not low.startswith(_TEST_INFRA_PREFIXES)
                ):
                    continue  # cheap filter first: most files of a repository are not test sources
                rel = Path(entry.path).relative_to(root_res).as_posix()
                if not is_test_guard_path(rel):
                    continue
                digest = _hash_guarded_file(Path(entry.path), max_bytes)
                if digest is not None:
                    out[rel] = digest
            except (OSError, ValueError):
                continue
    return out, complete


def snapshot_test_files(root: Path, **bounds: int) -> dict[str, str]:
    """Hashes of the guarded test files (see `scan_test_files` for the bounds)."""
    return scan_test_files(root, **bounds)[0]


def changed_test_files(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Guarded files modified, deleted or created between two COMPLETE snapshots."""
    return sorted(rel for rel in set(before) | set(after) if before.get(rel) != after.get(rel))


def test_files_changed_since(
    root: Path,
    before: dict[str, str],
    before_complete: bool,
    *,
    max_bytes: int = 2_000_000,
    **bounds: int,
) -> list[str]:
    """Guarded files changed since `before`, without ever accusing a file that was merely not walked.

    Modified and deleted files are found by re-hashing the very paths recorded at turn start, so a
    bounded walk that stops elsewhere the second time cannot make a file look deleted. Created files
    are reported only when both walks covered the whole tree.
    """
    try:
        root_res = root.resolve()
    except OSError:
        return []
    changed = {rel for rel, digest in before.items() if _hash_guarded_file(root_res / rel, max_bytes) != digest}
    if before_complete:
        after, after_complete = scan_test_files(root, max_bytes=max_bytes, **bounds)
        if after_complete:
            changed.update(rel for rel in after if rel not in before)
    return sorted(changed)


def extract_failing_test_names(output: str) -> list[str]:
    """Extract failing test names from Python, Go, Rust, Jest/JS/TS, Node, and Dart output."""
    if not output:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for rx in (_UNITTEST_FAIL_RE, _PYTEST_FAIL_RE, _GO_FAIL_RE, _RUST_FAIL_RE, _DART_FAIL_RE):
        for m in rx.finditer(output):
            name = m.group(1).strip()
            if name and name not in seen:
                seen.add(name)
                found.append(name)
    for m in _JEST_FAIL_RE.finditer(output):
        raw = m.group(1).strip()
        if not raw or raw.lower() in _JEST_IGNORE_HEADERS:
            continue
        if m.group(0).lstrip().startswith("●") and "›" not in raw:
            continue
        name = raw.split("›")[-1].strip() if "›" in raw else raw
        if name.endswith(":"):
            continue  # a section header (`✖ failing tests:` of `node --test`), not a test
        if name and name.lower() not in _JEST_IGNORE_HEADERS and name not in seen:
            seen.add(name)
            found.append(name)
    return found


def extract_ran_test_count(output: str) -> int | None:
    """Best-effort deterministic count of tests executed from runner output."""
    if not output:
        return None
    m = _RAN_UNITTEST_RE.search(output)
    if m:
        return int(m.group(1))
    m_jest = _RAN_JEST_RE.search(output)
    if m_jest:
        return int(m_jest.group(3))
    m_node = _RAN_NODE_RE.search(output)
    if m_node:
        return int(m_node.group(1))
    m_cargo = _RAN_CARGO_RE.search(output)
    if m_cargo:
        return int(m_cargo.group(1)) + int(m_cargo.group(2))
    m_pt_col = _RAN_PYTEST_COLLECTED_RE.search(output)
    if m_pt_col:
        return int(m_pt_col.group(1))
    m_pt = _RAN_PYTEST_SUMMARY_RE.search(output)
    if m_pt:
        return int(m_pt.group(1)) + int(m_pt.group(2) or 0)
    go_runs = len(_GO_RUN_RE.findall(output))
    if go_runs > 0:
        return go_runs
    return None


@dataclass(slots=True)
class PreyNode:
    """One active, deferred, stale, or solved sub-problem tracked by the harness."""

    id: str
    turn_number: int
    parent_id: str | None
    depth: int
    goal: str
    status: str = "active"  # "active" | "open" | "deferred" | "stale" | "solved"
    verify_command: str = ""
    strategy_level: int = 0
    attempts: int = 0
    last_error: str = ""
    last_error_sig: str = ""
    workaround_note: str = ""
    resources: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    kind: str = "bug"  # "bug" | "system" | "requirement"
    replayable: bool = True
    verified_epoch: int = -1

    def to_db_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "turn_number": self.turn_number,
            "parent_id": self.parent_id,
            "depth": self.depth,
            "goal": self.goal,
            "status": self.status,
            "verify_command": self.verify_command,
            "strategy_level": self.strategy_level,
            "attempts": self.attempts,
            "last_error": self.last_error,
            "last_error_sig": self.last_error_sig,
            "workaround_note": self.workaround_note,
            "resources_json": list(self.resources),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_db_row(cls, row: dict[str, Any]) -> PreyNode:
        try:
            res = json.loads(str(row.get("resources_json") or "[]"))
            res_list = [str(x) for x in res] if isinstance(res, list) else []
        except json.JSONDecodeError:
            res_list = []
        return cls(
            id=str(row["id"]),
            turn_number=int(row.get("turn_number", 0)),
            parent_id=str(row["parent_id"]) if row.get("parent_id") else None,
            depth=int(row.get("depth", 0)),
            goal=str(row.get("goal") or ""),
            status=str(row.get("status") or "open"),
            verify_command=str(row.get("verify_command") or ""),
            strategy_level=int(row.get("strategy_level", 0)),
            attempts=int(row.get("attempts", 0)),
            last_error=str(row.get("last_error") or ""),
            last_error_sig=str(row.get("last_error_sig") or ""),
            workaround_note=str(row.get("workaround_note") or ""),
            resources=res_list,
            created_at=str(row.get("created_at") or utc_now_iso()),
            updated_at=str(row.get("updated_at") or utc_now_iso()),
        )


def extract_tarantula_prey(text: str) -> tuple[str, list[dict[str, str]]]:
    """Extract `<tarantula_prey>` directives from text and return `(clean_text, directives)`."""
    if not text:
        return text, []
    matches = list(_PREY_BLOCK_RE.finditer(text))
    if not matches:
        return text.strip(), []

    directives: list[dict[str, str]] = []
    for m in matches:
        for raw_line in m.group(1).splitlines():
            line = raw_line.strip()
            if not line:
                continue
            low = line.lower()
            if low.startswith("push:"):
                goal = line[5:].strip()
                if goal:
                    directives.append({"op": "push", "value": goal[:240]})
            elif low.startswith("defer:"):
                rest = line[6:].strip()
                reason = rest
                workaround = ""
                if "|" in rest:
                    left, right = rest.split("|", 1)
                    reason = left.strip()
                    rlow = right.strip().lower()
                    if rlow.startswith("workaround:"):
                        workaround = right.strip()[11:].strip()
                    else:
                        workaround = right.strip()
                if reason:
                    directives.append({"op": "defer", "value": reason[:200], "workaround": workaround[:200]})
            elif low.startswith("solve:"):
                summary = line[6:].strip()
                directives.append({"op": "solve", "value": summary[:200]})

    clean = _PREY_BLOCK_RE.sub("", text).strip()
    return clean, directives


def _resolve_frame_rel(raw_path: str, root_res: Path, allow_sensitive: bool) -> str | None:
    cand_txt = (raw_path or "").strip()
    if cand_txt.startswith("file://"):
        cand_txt = cand_txt[7:]
    if not cand_txt:
        return None
    p = Path(cand_txt)
    resolved: Path | None = None
    if p.is_absolute():
        try:
            resolved = p.resolve()
        except OSError:
            return None
        if root_res not in resolved.parents:
            return None
        rel = norm_rel(resolved.relative_to(root_res).as_posix())
    else:
        rel = norm_rel(cand_txt)
        if not rel or rel.startswith("/") or ".." in Path(rel).parts:
            return None
        try:
            resolved = (root_res / rel).resolve()
        except OSError:
            return None
        if root_res not in resolved.parents:
            return None
    if not rel or rel.startswith(".spider") or not resolved.is_file():
        return None
    if not allow_sensitive and is_sensitive_path(rel):
        return None
    return rel


def extract_traceback_frames(
    output: str,
    root: Path,
    allow_sensitive: bool = False,
) -> list[tuple[str, int]]:
    """Return workspace-local `(rel_path, line_number)` pairs extracted from multi-language logs."""
    if not output:
        return []
    root_res = root.resolve()
    raw_hits: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()

    for rx in _FRAME_PATTERNS:
        for m in rx.finditer(output):
            rel = _resolve_frame_rel(m.group(1), root_res, allow_sensitive)
            if rel is None:
                continue
            lineno = max(1, int(m.group(2)))
            key = (rel, lineno)
            if key not in seen:
                seen.add(key)
                raw_hits.append(key)

    # Order non-test implementation frames first (usually where the bug lives), then test frames.
    non_test = [h for h in raw_hits if not _is_test_path(h[0])]
    test_hits = [h for h in raw_hits if _is_test_path(h[0])]
    return non_test + test_hits


_TRACEBACK_SPLIT_RE = re.compile(r"^Traceback \(most recent call last\):\s*$", re.MULTILINE)
MAX_MAPPED_SYMBOL_LINES = 120  # a "target" longer than this (a whole class, a 700-line loop) localises nothing


def extract_raise_sites(output: str, root: Path, allow_sensitive: bool = False) -> list[tuple[str, int]]:
    """Innermost project frame of each traceback: where the exception was actually raised.

    A traceback lists its frames from the caller down to the raise. When the failure is an exception
    thrown inside the project (not an assertion in the test), that last frame is the best single place to
    look, and it must not be crowded out by guesses.
    """
    if not output:
        return []
    root_res = root.resolve()
    sites: list[tuple[str, int]] = []
    for chunk in _TRACEBACK_SPLIT_RE.split(output)[1:]:
        last: tuple[str, int] | None = None
        for m in _FRAME_PATTERNS[0].finditer(chunk):
            rel = _resolve_frame_rel(m.group(1), root_res, allow_sensitive)
            if rel is not None and not _is_test_path(rel):
                last = (rel, max(1, int(m.group(2))))
            elif rel is None and last is not None and m.group(1).startswith(str(root_res)):
                continue
        if last is not None and last not in sites:
            sites.append(last)
    return sites


def _enclosing_symbol_span(root: Path, rel: str, lineno: int) -> tuple[int, int] | None:
    """Line span of the innermost function or method that contains `lineno`, when the file can be parsed."""
    best: tuple[int, int] | None = None
    for start_ln, end_ln, _lbl, _name in extract_code_symbols(root / rel) or ():
        if int(start_ln) <= lineno <= int(end_ln) and (best is None or int(end_ln) - int(start_ln) < best[1] - best[0]):
            best = (int(start_ln), int(end_ln))
    return best


def _read_window_block(
    root: Path,
    rel: str,
    center_line: int,
    window: int,
    extra_secret_vars: tuple[str, ...],
    span: tuple[int, int] | None = None,
    exact: tuple[int, int] | None = None,
) -> tuple[str, int, int] | None:
    fp = root / rel
    if not fp.is_file():
        return None
    try:
        lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if not lines:
        return None
    total = len(lines)
    start = max(1, center_line - window)
    end = min(total, center_line + window)
    if span is not None:
        # Stay inside the function the line belongs to: the lines of its neighbours explain nothing.
        s_lo, s_hi = max(1, span[0]), min(total, span[1])
        if s_hi - s_lo + 1 <= 2 * window + 1:
            start, end = s_lo, s_hi
        else:
            start, end = max(start, s_lo), min(end, s_hi)
    if exact is not None:
        start, end = max(1, exact[0]), min(total, exact[1])
    numbered = "\n".join(f"{i}: {lines[i - 1]}" for i in range(start, end + 1))
    clean_body = scrub_secrets(numbered, extra_env_vars=extra_secret_vars)
    header = f"#### `{rel}` (lines {start}-{end}/{total}, focus L{center_line})"
    return f"{header}\n```text\n{clean_body}\n```", start, end


def _find_matching_symbol_lines(root: Path, rel: str, query_tokens: set[str]) -> list[int]:
    """Return 1-based line numbers of top-level symbols matching `query_tokens`."""
    fp = root / rel
    if not query_tokens or not fp.is_file():
        return []
    entries = extract_code_symbols(fp)
    if not entries:
        return []
    scored: list[tuple[int, int]] = []
    for ln, _end, lbl, sym_name in entries:
        if fp.suffix.lower() == ".py" and " def " not in lbl and " class " not in lbl:
            continue
        low = sym_name.lower()
        parts = {p for p in low.split("_") if len(p) >= 3}
        score = 0
        if sym_name in query_tokens or low in query_tokens:
            score += 5
        score += 2 * len(parts & query_tokens)
        if score > 0:
            scored.append((score, int(ln)))
    scored.sort(key=lambda kv: (-kv[0], kv[1]))
    return [ln for _sc, ln in scored[:3]]


_TEST_BUILTIN_SKIP = frozenset({
    "self", "cls", "assertEqual", "assertNotEqual", "assertTrue", "assertFalse", "assertIs",
    "assertIsNot", "assertIsNone", "assertIsNotNone", "assertIn", "assertNotIn", "assertRaises",
    "assertAlmostEqual", "assertGreater", "assertLess", "len", "str", "int", "float", "list",
    "dict", "set", "tuple", "range", "min", "max", "sum", "round", "isinstance", "sorted", "any", "all",
})


def _extract_test_body_calls_and_ids(root: Path, rel: str, test_names: list[str]) -> dict[str, tuple[list[str], set[str]]]:
    """Map each failing test name to `(ordered_called_names, all_referenced_ids)` (AST for Python, lexical for other languages)."""
    if not test_names:
        return {}
    fp = root / rel
    if not fp.is_file():
        return {}
    if fp.suffix.lower() != ".py":
        try:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return {}
        out_non_py: dict[str, tuple[list[str], set[str]]] = {}
        for tname in test_names:
            leaf = re.split(r"(?:::|/|›|\.)", tname)[-1].strip()
            if not leaf:
                continue
            hit_idx = next((i for i, ln in enumerate(lines) if leaf in ln), -1)
            if hit_idx < 0:
                continue
            snippet = "\n".join(lines[max(0, hit_idx) : min(len(lines), hit_idx + 35)])
            ids_ordered: list[str] = []
            ids_set: set[str] = set()
            for m_id in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]{2,})\b", snippet):
                tok = m_id.group(1)
                if tok not in ids_set:
                    ids_set.add(tok)
                    ids_set.add(tok.lower())
                    ids_ordered.append(tok)
            out_non_py[tname] = (ids_ordered, ids_set)
        return out_non_py
    try:
        tree = ast.parse(fp.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return {}
    wanted = set(test_names)
    out: dict[str, tuple[list[str], set[str]]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in wanted:
            calls: list[str] = []
            seen_calls: set[str] = set()
            ids: set[str] = set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    fn = sub.func
                    cname = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
                    if cname and cname not in _TEST_BUILTIN_SKIP and not cname.startswith("assert"):
                        if cname not in seen_calls:
                            seen_calls.add(cname)
                            calls.append(cname)
                if isinstance(sub, ast.Name):
                    ids.add(sub.id)
                    ids.add(sub.id.lower())
                elif isinstance(sub, ast.Attribute):
                    ids.add(sub.attr)
                    ids.add(sub.attr.lower())
            out[node.name] = (calls, ids)
    return out


def _extract_test_body_identifiers(root: Path, rel: str, failing_tests: list[str]) -> set[str]:
    """Collect identifiers referenced inside failing test methods (0 LLM calls)."""
    combined: set[str] = set()
    for _calls, ids in _extract_test_body_calls_and_ids(root, rel, failing_tests).values():
        combined.update(ids)
    return combined


def _map_failing_tests_to_sources(
    root: Path,
    db: SpiderDB,
    seed_rel_paths: list[str],
    failing_tests: list[str],
    allow_sensitive: bool,
) -> list[tuple[str, str, str, int, int]]:
    """Deterministically map failing test functions to target source symbols `(test, rel, sym, start, end)`."""
    if not failing_tests:
        return []
    mappings: list[tuple[str, str, str, int, int]] = []
    seen_pairs: set[tuple[str, str, str]] = set()
    for test_rel in seed_rel_paths:
        if not _is_test_path(test_rel):
            continue
        row = db.get_file_row(test_rel)
        if row is None:
            continue
        src_neighbors: list[tuple[str, list[tuple[int, int, str, str]]]] = []
        for nb in db.get_file_neighbors(int(row["id"]), limit=10):
            if str(nb.get("rel_type") or "").upper() != "IMPORTS":
                continue
            nb_path = norm_rel(str(nb["path"]))
            if not nb_path or _is_test_path(nb_path):
                continue
            if not allow_sensitive and is_sensitive_path(nb_path):
                continue
            syms = extract_code_symbols(root / nb_path)
            if syms:
                src_neighbors.append((nb_path, syms))
        if not src_neighbors:
            continue

        body_info = _extract_test_body_calls_and_ids(root, test_rel, failing_tests)
        for tname in failing_tests:
            calls, ids = body_info.get(tname, ([], set()))
            stem = tname[5:] if tname.startswith("test_") else (tname[4:] if tname.startswith("Test") else tname)
            stem_parts = {s for s in re.split(r"[_\W]+", stem.lower()) if len(s) >= 3}
            best: tuple[int, str, str, int, int] | None = None
            for nb_path, syms in src_neighbors:
                for start_ln, end_ln, lbl, sym_name in syms:
                    if (root / nb_path).suffix.lower() == ".py" and " def " not in lbl and " class " not in lbl:
                        continue
                    if int(end_ln) - int(start_ln) + 1 > MAX_MAPPED_SYMBOL_LINES:
                        continue  # naming a 1 000-line class as "the target function" sends the model the wrong way
                    score = 0
                    if sym_name in calls:
                        score += 10
                    elif sym_name in ids or sym_name.lower() in ids:
                        score += 6
                    sym_parts = {p for p in re.split(r"[_\W]+", sym_name.lower()) if len(p) >= 3}
                    score += 2 * len(sym_parts & stem_parts)
                    if score > 0:
                        cand = (score, nb_path, sym_name, start_ln, end_ln)
                        if best is None or cand > best:
                            best = cand
            if best is not None:
                _sc, nb_path, sym_name, start_ln, end_ln = best
                key = (tname, nb_path, sym_name)
                if key not in seen_pairs:
                    seen_pairs.add(key)
                    mappings.append((tname, nb_path, sym_name, start_ln, end_ln))
                    if len(mappings) >= 8:
                        return mappings
    return mappings


_EXTERNAL_ERR_RE = re.compile(
    r"\b(?:ModuleNotFoundError|ImportError|HTTPError|URLError|SSLError|OperationalError|"
    r"UnicodeDecodeError|JSONDecodeError|TimeoutError|AttributeError|TypeError|"
    r"PermissionError|FileNotFoundError|ENOENT)\b"
)
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")


def suggest_web_query_for_error(
    output: str,
    root: Path,
    extra_secret_vars: tuple[str, ...] = (),
) -> str | None:
    """Build a sanitized web search query for L2 when output shows an external/runtime error."""
    if not output:
        return None
    err_lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    picked = ""
    for ln in reversed(err_lines):
        if _EXTERNAL_ERR_RE.search(ln):
            picked = ln
            break
    if not picked:
        return None
    # Ignore pure workspace assertion failures
    if picked.startswith("AssertionError") or "AssertionError:" in picked:
        return None

    clean = picked
    for root_str in {str(root), str(root.resolve())}:
        if root_str:
            clean = clean.replace(root_str, "")
    clean = _EMAIL_RE.sub("", clean)
    clean = re.sub(r"[A-Za-z]:\\[^\s'\"]+|/(?:[^\s/'\":]+/)*[^\s/'\":]*", "", clean)
    clean = re.sub(r"\bline\s+\d+\b", "", clean, flags=re.IGNORECASE)
    clean = scrub_secrets(clean, extra_env_vars=extra_secret_vars)
    clean = " ".join(clean.replace('"', "").replace("'", "").split()).strip(" .:-")
    if len(clean) < 6:
        return None
    return clean[:90].strip()


_SYSTEM_FAILURE_CLASSES = frozenset({
    "sandbox_hidden",
    "missing_tool",
    "timeout",
    "service_unreachable",
    "permission_denied",
    "build_error",
})

_SYSTEM_ESCALATION_HINTS: dict[tuple[str, int], str] = {
    ("sandbox_hidden", 1): "System Prey L1 (Sandbox): Binary exists outside the sandbox (`[SANDBOX]` note above). Use an available workspace/system alternative or ask to add its path to `[exec].sandbox_ro_paths`.",
    ("sandbox_hidden", 2): "System Prey L2 (Sandbox): Avoid relying on hidden host tools; check which system binaries or pure-stdlib commands are visible inside the sandbox.",
    ("sandbox_hidden", 3): "System Prey L3 (Sandbox): Required tool is outside sandbox visibility. Deliver any completed code changes and report the exact `[SANDBOX]` path needed.",
    ("missing_tool", 1): "System Prey L1 (Missing Tool): Required binary/module is missing. Check available alternatives (`which`, `python3 -m unittest`), or install cleanly if execution policy permits.",
    ("missing_tool", 2): "System Prey L2 (Missing Tool): Previous attempt could not run the binary/package. Switch to a pre-installed stdlib/system tool or narrow check before retrying.",
    ("missing_tool", 3): "System Prey L3 (Missing Tool): Executable remains unavailable. Deliver finished work and report honestly which check could not run due to the missing tool.",
    ("timeout", 1): "System Prey L1 (Timeout): Command timed out (group terminated). Check for blocking daemons, interactive prompts, or slow loops; run a narrower target or increase timeout.",
    ("timeout", 2): "System Prey L2 (Timeout): Timed out again. Run a single targeted test/command without blocking background processes (use `background=True` for servers).",
    ("timeout", 3): "System Prey L3 (Timeout): Command keeps timing out. Report the exact step/command that hangs without claiming verified completion.",
    ("service_unreachable", 1): "System Prey L1 (Service): Connection/DNS failed. Remember background servers must be started via `exec(background=True)` (or `keep=True` when allowed) or probed within the same command.",
    ("service_unreachable", 2): "System Prey L2 (Service): Service still unreachable. Inspect `.spider/runs/bg-*.log` or listening ports/sockets before retrying.",
    ("service_unreachable", 3): "System Prey L3 (Service): Target endpoint/service stays unreachable. Report the exact connection error cleanly.",
    ("permission_denied", 1): "System Prey L1 (Permissions): Operation denied. Keep writes inside the project or check file modes / permissions profile (`--permissions open` on disposable hosts).",
    ("permission_denied", 2): "System Prey L2 (Permissions): Still denied. Choose a workspace-local path or alternative tool that avoids restricted paths.",
    ("permission_denied", 3): "System Prey L3 (Permissions): Blocked by OS/sandbox permissions. Report the denied path/action without bypassing security policy.",
    ("build_error", 1): "System Prey L1 (Build/Syntax): Compilation or build check failed. Inspect the exact compiler frame/error above and fix the syntax/type error directly.",
    ("build_error", 2): "System Prey L2 (Build/Syntax): Build still failing. Check imports/types of dependent modules shown in the envelope or run syntax check on edited files.",
    ("build_error", 3): "System Prey L3 (Build/Syntax): Build keeps failing. Isolate the minimal failing symbol/file or report the exact compiler blocker.",
}


def classify_exec_failure(output: str, command: str = "") -> str:
    """Classify a failed `exec` output into a deterministic system/test failure category (0 LLM calls)."""
    low = (output or "").lower()
    if "[sandbox]" in low:
        return "sandbox_hidden"
    if "exit_code=124" in low or "timeout after " in low:
        return "timeout"
    if (
        "exit_code=127" in low
        or "command not found" in low
        or "no module named" in low
        or "executable file not found" in low
    ):
        return "missing_tool"
    if (
        "connection refused" in low
        or "failed to connect" in low
        or "could not resolve host" in low
        or "name or service not known" in low
        or "econnrefused" in low
    ):
        return "service_unreachable"
    if "permission denied" in low or "operation not permitted" in low:
        return "permission_denied"
    if (
        "syntaxerror:" in low
        or "error ts" in low
        or "error[e" in low
        or "compile error" in low
        or ("build" in (command or "").lower() and "error:" in low)
    ):
        return "build_error"
    return "test_failure"


class PreyEngine:
    """Lazy Tarantula prey stack: only activates on failure, explicit directives, or always_active."""

    def __init__(
        self,
        paths: SpiderPaths,
        db: SpiderDB,
        config: PreyConfig,
        *,
        turn_number: int,
        user_request: str,
        privacy_config: PrivacyConfig | None = None,
        secret_env_vars: tuple[str, ...] = (),
        resume_previous: bool = False,
        include_strategy: bool = True,
        envelop_max_tokens_override: int | None = None,
    ) -> None:
        self.paths = paths
        self.db = db
        self.config = config
        self.turn_number = turn_number
        self.user_request = user_request
        self.privacy_config = privacy_config or PrivacyConfig()
        self.secret_env_vars = secret_env_vars
        self._resume_previous = bool(resume_previous)
        self.include_strategy = bool(include_strategy)
        self.envelop_max_tokens_override = envelop_max_tokens_override
        self._nodes: list[PreyNode] = []
        self._carryover_deferred: list[PreyNode] = []
        self._enveloped_windows: set[tuple[str, int]] = set()
        self._enveloped_files: set[str] = set()
        self._last_failing_by_cmd: dict[str, set[str]] = {}
        self._last_ran_count_by_cmd: dict[str, int] = {}
        self._traced: set[tuple[str, frozenset[str]]] = set()
        self._last_test_hashes_by_cmd: dict[str, dict[str, str]] = {}
        self._pending_solve_probes: list[dict[str, str]] = []
        self._attempt_ledger: dict[str, list[tuple[str, str]]] = {}
        self._recent_actions: list[str] = []
        self._node_seq = 0

        if config.enabled:
            if self._resume_previous:
                existing = db.list_prey_nodes(statuses=("active", "open", "deferred", "stale"))
                self._nodes = [PreyNode.from_db_row(r) for r in existing]
                has_active = any(n.status == "active" for n in self._nodes)
                for n in self._nodes:
                    if n.status == "stale":
                        n.status = "active" if not has_active else "open"
                        has_active = True
                        n.updated_at = utc_now_iso()
                        self.db.upsert_prey_node(n.to_db_row())
            else:
                # Default turn-isolated lazy stack: old open/stale/deferred items do NOT hijack an unrelated turn.
                carry = db.list_prey_nodes(statuses=("deferred",))
                self._carryover_deferred = [PreyNode.from_db_row(r) for r in carry]
            self._node_seq = len(self._nodes)
            if config.always_active and not self._nodes:
                self._ensure_active_root()

    def wants_trace(self, command: str, failing_tests: list[str]) -> bool:
        """True when repeating this failing check under the line tracer is allowed and worth it."""
        if not self.config.enabled or not bool(getattr(self.config, "trace_failing_tests", False)):
            return False
        mode = str(getattr(self.config, "trace_mode", "always") or "always").strip().lower()
        if mode == "off":
            return False
        if not failing_tests or unittest_invocation(command, self.paths.root) is None or len(self._traced) >= 2:
            return False
        if mode == "l2":
            cur = self.active_node()
            if cur is None or (cur.strategy_level < 2 and cur.attempts < 1):
                return False
        key = (_cmd_key_norm(command), frozenset(failing_tests))
        if key in self._traced:
            return False
        self._traced.add(key)
        return True

    def snapshot_state(self) -> dict[str, Any]:
        """Capture prey node statuses, attempt counters, and test history for rewind restoration."""
        return {
            "nodes": [
                {
                    **n.to_db_row(),
                    "kind": n.kind,
                    "replayable": n.replayable,
                    "verified_epoch": n.verified_epoch,
                }
                for n in self._nodes
            ],
            "last_failing": {k: set(v) for k, v in self._last_failing_by_cmd.items()},
            "last_ran": dict(self._last_ran_count_by_cmd),
            "ledger": {k: list(v) for k, v in self._attempt_ledger.items()},
        }

    def on_rewind(self, snapshot: dict[str, Any] | None = None) -> None:
        """Reset enveloped cache on [TIME_REWIND] and restore prey node statuses from the restored checkpoint."""
        self._enveloped_windows.clear()
        self._enveloped_files.clear()
        self._pending_solve_probes.clear()
        if not snapshot or not isinstance(snapshot, dict):
            return
        restored: list[PreyNode] = []
        for raw in snapshot.get("nodes") or []:
            node = PreyNode.from_db_row(raw)
            node.kind = str(raw.get("kind") or "bug")
            node.replayable = bool(raw.get("replayable", True))
            node.verified_epoch = int(raw.get("verified_epoch", -1))
            restored.append(node)
        snap_ids = {n.id for n in restored}
        # Any node created purely after the restored checkpoint belongs to the discarded branch.
        for n in self._nodes:
            if n.id not in snap_ids and n.status != "solved":
                n.status = "stale"
                n.updated_at = utc_now_iso()
                self.db.upsert_prey_node(n.to_db_row())
        self._nodes = restored
        for n in self._nodes:
            self.db.upsert_prey_node(n.to_db_row())
        self._last_failing_by_cmd = {k: set(v) for k, v in (snapshot.get("last_failing") or {}).items()}
        self._last_ran_count_by_cmd = dict(snapshot.get("last_ran") or {})
        self._attempt_ledger = {k: list(v) for k, v in (snapshot.get("ledger") or {}).items()}

    def note_action(self, summary: str) -> None:
        """Remember a short workspace mutation/action description to label subsequent failure attempts."""
        s = " ".join((summary or "").split())[:90]
        if s:
            self._recent_actions.append(s)
            if len(self._recent_actions) > 6:
                del self._recent_actions[:-6]

    def record_attempt(self, node_id: str, action: str, error_sig: str) -> None:
        """Append a factual `(attempt, outcome)` entry to the node's retry ledger."""
        act = " ".join((action or "attempt").split())[:70]
        sig = " ".join((error_sig or "failed").split())[:80]
        hist = self._attempt_ledger.setdefault(node_id, [])
        entry = (act, sig)
        if not hist or hist[-1] != entry:
            hist.append(entry)
            if len(hist) > 4:
                del hist[:-4]

    @property
    def nodes(self) -> list[PreyNode]:
        return list(self._nodes)

    def _next_id(self) -> str:
        self._node_seq += 1
        existing_ids = {n.id for n in self._nodes}
        while True:
            cand = f"prey-t{self.turn_number:04d}-{self._node_seq}"
            if cand not in existing_ids and self.db.conn.execute(
                "SELECT 1 FROM prey_nodes WHERE id = ?", (cand,)
            ).fetchone() is None:
                return cand
            self._node_seq += 1

    def active_node(self) -> PreyNode | None:
        for n in reversed(self._nodes):
            if n.status == "active":
                return n
        for n in reversed(self._nodes):
            if n.status == "open":
                return n
        return None

    def _ensure_active_root(self, goal: str | None = None, verify_command: str = "") -> PreyNode:
        cur = self.active_node()
        if cur is not None:
            if cur.status != "active":
                cur.status = "active"
                cur.updated_at = utc_now_iso()
                self.db.upsert_prey_node(cur.to_db_row())
            return cur
        node = PreyNode(
            id=self._next_id(),
            turn_number=self.turn_number,
            parent_id=None,
            depth=0,
            goal=(goal or self.user_request.strip().splitlines()[0])[:240],
            status="active",
            verify_command=verify_command,
        )
        self._nodes.append(node)
        self.db.upsert_prey_node(node.to_db_row())
        return node

    def _promote_next_pending(self, *, exclude_id: str | None = None) -> PreyNode | None:
        if self.active_node() is not None:
            return self.active_node()
        for preferred in ("open", "deferred"):
            for n in reversed(self._nodes):
                if n.id == exclude_id:
                    continue
                if n.status == preferred:
                    n.status = "active"
                    n.updated_at = utc_now_iso()
                    self.db.upsert_prey_node(n.to_db_row())
                    return n
        return None

    def apply_directives(self, directives: list[dict[str, str]]) -> list[str]:
        """Apply `<tarantula_prey>` directives cleanly within configured bounds."""
        if not self.config.enabled or not directives:
            return []
        notes: list[str] = []
        for d in directives:
            op = d.get("op", "")
            val = (d.get("value") or "").strip()
            if op == "push" and val:
                parent = self._ensure_active_root()
                unresolved = [n for n in self._nodes if n.status != "solved"]
                if parent.depth >= self.config.max_depth:
                    notes.append(f"[PREY_CAP] Max decomposition depth ({self.config.max_depth}) reached.")
                    continue
                if len(unresolved) >= self.config.max_nodes:
                    notes.append(f"[PREY_CAP] Max active prey nodes ({self.config.max_nodes}) reached.")
                    continue
                parent.status = "open"
                parent.updated_at = utc_now_iso()
                self.db.upsert_prey_node(parent.to_db_row())
                child = PreyNode(
                    id=self._next_id(),
                    turn_number=self.turn_number,
                    parent_id=parent.id,
                    depth=parent.depth + 1,
                    goal=val,
                    status="active",
                )
                self._nodes.append(child)
                self.db.upsert_prey_node(child.to_db_row())
                notes.append(f"[PREY_PUSHED id={child.id} depth={child.depth}] {child.goal}")
            elif op == "defer" and val:
                cur = self._ensure_active_root()
                cur.status = "deferred"
                cur.last_error = val
                cur.workaround_note = (d.get("workaround") or val)[:200]
                cur.updated_at = utc_now_iso()
                self.db.upsert_prey_node(cur.to_db_row())
                nxt = self._promote_next_pending(exclude_id=cur.id)
                notes.append(
                    f"[PREY_DEFERRED id={cur.id}] Parked for revisit: {cur.workaround_note}"
                    + (f" -> Resuming {nxt.id}: {nxt.goal}" if nxt and nxt.id != cur.id else "")
                )
            elif op == "solve":
                cur = self.active_node()
                if cur is not None:
                    vcmd = (cur.verify_command or "").strip()
                    if vcmd and _cmd_key_norm(vcmd):
                        self._pending_solve_probes.append(
                            {
                                "node_id": cur.id,
                                "command": vcmd,
                                "goal": cur.goal,
                                "summary": val,
                            }
                        )
                        notes.append(
                            f"[PREY_SOLVE_VERIFY id={cur.id}] Verifying `{vcmd}` before closing `{cur.goal}`."
                        )
                    else:
                        cur.status = "solved"
                        cur.workaround_note = ""
                        cur.updated_at = utc_now_iso()
                        self.db.upsert_prey_node(cur.to_db_row())
                        nxt = self._promote_next_pending()
                        notes.append(
                            f"[PREY_SOLVED id={cur.id}] {val or cur.goal}"
                            + (f" -> Next {nxt.id}: {nxt.goal}" if nxt else "")
                        )
        return notes

    def pop_pending_solve_probes(self) -> list[dict[str, str]]:
        """Drain queued `solve:` verification probes to be executed by the harness."""
        items = list(self._pending_solve_probes)
        self._pending_solve_probes.clear()
        return items

    def resolve_solve_probe(self, node_id: str, passed: bool, detail: str = "") -> str:
        """Close or keep open a node after its queued `solve:` probe finished."""
        node = next((n for n in self._nodes if n.id == node_id), None)
        if node is None:
            return ""
        if passed:
            node.status = "solved"
            node.workaround_note = ""
            node.updated_at = utc_now_iso()
            self.db.upsert_prey_node(node.to_db_row())
            nxt = self._promote_next_pending()
            return (
                f"[PREY_SOLVED id={node.id}] Verified `{node.verify_command}`."
                + (f" -> Next {nxt.id}: {nxt.goal}" if nxt else "")
            )
        node.status = "active"
        node.attempts += 1
        err_line = (detail.strip().splitlines()[-1] if detail.strip() else "verification failed")[:180]
        node.last_error = err_line
        node.updated_at = utc_now_iso()
        self.db.upsert_prey_node(node.to_db_row())
        self.record_attempt(node.id, f"solve:{node.verify_command[:40]}", err_line)
        return f"[PREY_SOLVE_REFUSED id={node.id}] `{node.verify_command}` still fails: {err_line}"

    def register_requirements(self, raw_reqs: Any, *, current_epoch: int = 0) -> list[PreyNode]:
        """Register declarative task requirements with probes from `plan.requirements`."""
        _ = current_epoch
        if not self.config.enabled or not isinstance(raw_reqs, list):
            return []
        registered: list[PreyNode] = []
        by_goal = {n.goal: n for n in self._nodes if n.kind == "requirement"}
        for item in raw_reqs[:5]:
            if not isinstance(item, dict):
                continue
            goal = str(item.get("goal") or "").strip()[:220]
            probe = str(item.get("probe") or item.get("command") or "").strip()
            replayable = bool(item.get("replayable", True))
            if not goal or not probe:
                continue
            existing = by_goal.get(goal)
            if existing is not None:
                existing.verify_command = probe
                existing.replayable = replayable
                if existing.status == "solved":
                    existing.status = "open"
                    existing.verified_epoch = -1
                existing.updated_at = utc_now_iso()
                self.db.upsert_prey_node(existing.to_db_row())
                registered.append(existing)
                continue
            node = PreyNode(
                id=self._next_id(),
                turn_number=self.turn_number,
                parent_id=None,
                depth=0,
                goal=goal,
                status="open",
                verify_command=probe,
                kind="requirement",
                replayable=replayable,
                verified_epoch=-1,
            )
            self._nodes.append(node)
            by_goal[goal] = node
            self.db.upsert_prey_node(node.to_db_row())
            registered.append(node)
        return registered

    def mark_requirements_verified(self, cmd: str, epoch: int) -> None:
        cmd_key = _cmd_key_norm(cmd)
        if not cmd_key:
            return
        for n in self._nodes:
            if n.kind == "requirement" and _cmd_key_norm(n.verify_command) == cmd_key:
                n.verified_epoch = epoch
                n.status = "solved"
                n.updated_at = utc_now_iso()
                self.db.upsert_prey_node(n.to_db_row())

    def stale_requirement_nodes(self, current_epoch: int) -> list[PreyNode]:
        """Requirement preys whose probe is replayable and no longer verified at `current_epoch`."""
        return [
            n
            for n in self._nodes
            if n.kind == "requirement"
            and n.replayable
            and bool(n.verify_command.strip())
            and (n.status != "solved" or n.verified_epoch < current_epoch)
        ]

    def record_requirement_result(self, node_id: str, passed: bool, current_epoch: int, detail: str = "") -> None:
        node = next((n for n in self._nodes if n.id == node_id), None)
        if node is None:
            return
        if passed:
            node.status = "solved"
            node.verified_epoch = current_epoch
            node.workaround_note = ""
        else:
            node.status = "active"
            node.verified_epoch = -1
            node.attempts += 1
            node.last_error = (detail.strip().splitlines()[-1] if detail.strip() else "requirement probe failed")[:180]
        node.updated_at = utc_now_iso()
        self.db.upsert_prey_node(node.to_db_row())

    def _snapshot_test_hashes(self, extra_files: list[str] | None = None) -> dict[str, str]:
        candidates: list[str] = []
        seen: set[str] = set()
        for rel in extra_files or ():
            nr = norm_rel(rel)
            if nr and _is_test_path(nr) and nr not in seen:
                seen.add(nr)
                candidates.append(nr)
        for row in self.db.list_all_files():
            nr = norm_rel(str(row["path"]))
            if nr and _is_test_path(nr) and nr not in seen:
                seen.add(nr)
                candidates.append(nr)
                if len(candidates) >= 40:
                    break
        hashes: dict[str, str] = {}
        for nr in sorted(candidates):
            fp = self.paths.root / nr
            if fp.is_file():
                try:
                    hashes[nr] = hashlib.sha256(fp.read_bytes()).hexdigest()
                except OSError:
                    continue
            else:
                hashes[nr] = "<deleted>"
        return hashes

    def reconcile_test_failures(
        self,
        failing_tests: list[str],
        command: str,
        *,
        output: str = "",
        files_touched: list[str] | None = None,
    ) -> tuple[bool, list[str], list[str]]:
        """Auto-split multiple failing tests into child prey nodes and detect honest monotonic progress."""
        if not self.config.enabled or not failing_tests:
            return False, [], []
        cmd_key = _cmd_key_norm(command) or "<check>"
        curr = set(failing_tests)
        prev = self._last_failing_by_cmd.get(cmd_key)
        self._last_failing_by_cmd[cmd_key] = curr

        ran_count = extract_ran_test_count(output)
        prev_ran = self._last_ran_count_by_cmd.get(cmd_key)
        if ran_count is not None:
            self._last_ran_count_by_cmd[cmd_key] = ran_count

        curr_hashes = self._snapshot_test_hashes(files_touched)
        prev_hashes = self._last_test_hashes_by_cmd.get(cmd_key)
        self._last_test_hashes_by_cmd[cmd_key] = curr_hashes

        test_files_changed = (prev_hashes is not None and curr_hashes != prev_hashes) or any(
            _is_test_path(norm_rel(f)) for f in (files_touched or ())
        )
        suite_shrank = prev_ran is not None and ran_count is not None and ran_count < prev_ran

        if prev is not None:
            newly_solved = sorted(prev - curr)
            regressed = sorted(curr - prev)
            monotonic_progress = (
                bool(newly_solved)
                and not regressed
                and len(curr) < len(prev)
                and not test_files_changed
                and not suite_shrank
            )
        else:
            newly_solved = []
            monotonic_progress = False

        if len(failing_tests) >= 2 or prev is not None:
            root = self._ensure_active_root(verify_command=command)
            existing_by_goal = {n.goal: n for n in self._nodes}
            if not test_files_changed and not suite_shrank:
                for solved_name in newly_solved:
                    goal = f"Fix failing test: {solved_name}"
                    node = existing_by_goal.get(goal)
                    if node is not None and node.status != "solved":
                        node.status = "solved"
                        node.workaround_note = ""
                        node.updated_at = utc_now_iso()
                        self.db.upsert_prey_node(node.to_db_row())

            if root.depth < self.config.max_depth:
                unresolved = [n for n in self._nodes if n.status != "solved"]
                first_open_child: PreyNode | None = None
                for tname in failing_tests:
                    goal = f"Fix failing test: {tname}"
                    node = existing_by_goal.get(goal)
                    if node is None:
                        if len(unresolved) >= self.config.max_nodes:
                            break
                        node = PreyNode(
                            id=self._next_id(),
                            turn_number=self.turn_number,
                            parent_id=root.id,
                            depth=root.depth + 1,
                            goal=goal,
                            status="open",
                            verify_command=command,
                        )
                        self._nodes.append(node)
                        existing_by_goal[goal] = node
                        unresolved.append(node)
                        self.db.upsert_prey_node(node.to_db_row())
                    elif node.status == "solved":
                        # Regression: a previously passing/solved test failed again -> reopen it.
                        node.status = "open"
                        node.workaround_note = ""
                        node.updated_at = utc_now_iso()
                        self.db.upsert_prey_node(node.to_db_row())
                        if node not in unresolved:
                            unresolved.append(node)
                    if first_open_child is None and node.status != "solved":
                        first_open_child = node
                if first_open_child is not None:
                    if root.status == "active" and first_open_child.id != root.id:
                        root.status = "open"
                        root.updated_at = utc_now_iso()
                        self.db.upsert_prey_node(root.to_db_row())
                    if first_open_child.status != "active":
                        first_open_child.status = "active"
                        first_open_child.updated_at = utc_now_iso()
                        self.db.upsert_prey_node(first_open_child.to_db_row())

        return monotonic_progress, newly_solved, list(failing_tests)

    def _collect_import_neighbors(
        self,
        seed_rel_paths: list[str],
        output: str,
        allow_sensitive: bool,
    ) -> list[tuple[str, int]]:
        """Return targeted lines in 1-2 hop imported files connected to failing traceback files."""
        seed_set = set(seed_rel_paths)
        neighbors: list[tuple[str, int]] = []
        seen: set[str] = set(seed_rel_paths) | set(self._enveloped_files)
        failing_tests = extract_failing_test_names(output or "")
        query_tokens = {
            tok for tok in re.findall(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b", output or "")
            if not tok.startswith("test_")
        }
        for ft in failing_tests:
            stem = ft[5:] if ft.startswith("test_") else ft
            for sub in stem.lower().split("_"):
                if len(sub) >= 3:
                    query_tokens.add(sub)
        for rel in seed_set:
            if _is_test_path(rel):
                query_tokens.update(_extract_test_body_identifiers(self.paths.root, rel, failing_tests))

        frontier = list(seed_rel_paths)
        for hop in range(2):
            next_frontier: list[str] = []
            for rel in frontier:
                row = self.db.get_file_row(rel)
                if row is None:
                    continue
                for nb in self.db.get_file_neighbors(int(row["id"]), limit=8):
                    if str(nb.get("rel_type") or "").upper() != "IMPORTS":
                        continue
                    nb_path = norm_rel(str(nb["path"]))
                    if not nb_path or nb_path in seen or _is_test_path(nb_path):
                        continue
                    if not allow_sensitive and is_sensitive_path(nb_path):
                        continue
                    fp = self.paths.root / nb_path
                    if not fp.is_file():
                        continue
                    seen.add(nb_path)
                    next_frontier.append(nb_path)
                    try:
                        lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
                    except OSError:
                        continue
                    if 1 <= len(lines) <= 45:
                        neighbors.append((nb_path, 1))
                    elif hop == 0:
                        for sym_line in _find_matching_symbol_lines(self.paths.root, nb_path, query_tokens):
                            neighbors.append((nb_path, sym_line))
            frontier = next_frontier
        return neighbors

    def _ensure_system_node(self, failure_class: str, command: str) -> PreyNode:
        cmd_key = _cmd_key_norm(command)
        goal = f"Resolve system failure ({failure_class}): {command[:140]}"
        for n in self._nodes:
            if n.kind == "system" and (
                (cmd_key and _cmd_key_norm(n.verify_command) == cmd_key) or n.goal == goal
            ):
                if n.status == "solved":
                    n.status = "active"
                elif n.status != "active":
                    n.status = "active"
                n.updated_at = utc_now_iso()
                self.db.upsert_prey_node(n.to_db_row())
                return n
        parent = self.active_node()
        if parent is not None and parent.depth < self.config.max_depth and len([x for x in self._nodes if x.status != "solved"]) < self.config.max_nodes:
            node = PreyNode(
                id=self._next_id(),
                turn_number=self.turn_number,
                parent_id=parent.id,
                depth=parent.depth + 1,
                goal=goal[:240],
                status="active",
                verify_command=command,
                kind="system",
            )
            parent.status = "open"
            self.db.upsert_prey_node(parent.to_db_row())
        else:
            node = self._ensure_active_root(goal=goal[:240], verify_command=command)
            node.kind = "system"
            if command:
                node.verify_command = command
            return node
        self._nodes.append(node)
        self.db.upsert_prey_node(node.to_db_row())
        return node

    def envelop_failure(
        self,
        output: str,
        command: str = "",
        active_themes: list[str] | None = None,
        files_touched: list[str] | None = None,
        trace: dict[str, Any] | None = None,
        failure_class: str = "",
    ) -> str:
        """Auto-attach bounded traceback windows + 1-hop dependencies + factual escalation (0 LLM calls)."""
        _ = active_themes
        _ = files_touched
        if not self.config.enabled:
            return ""
        f_class = failure_class or (classify_exec_failure(output, command) if command else "test_failure")
        if f_class in _SYSTEM_FAILURE_CLASSES and command:
            node = self._ensure_system_node(f_class, command)
        else:
            node = self._ensure_active_root(verify_command=command)
        node.attempts += 1
        if command and not node.verify_command:
            node.verify_command = command
        first_err = ""
        for ln in reversed((output or "").splitlines()):
            s = ln.strip()
            if s and any(k in s for k in ("Error", "Exception", "FAILED", "errno", "not found", "Timeout", "refused", "denied")):
                first_err = s[:200]
                break
        node.last_error = first_err or (output.strip().splitlines()[-1][:200] if output.strip() else "failed")
        raw_sig = extract_error_signature(output or "") or node.last_error
        norm_sig = _normalize_signature(raw_sig)
        if node.last_error_sig and norm_sig != node.last_error_sig:
            node.strategy_level = 1
        else:
            node.strategy_level = min(3, max(1, node.strategy_level + 1))
        node.last_error_sig = norm_sig
        node.updated_at = utc_now_iso()

        act_label = self._recent_actions[-1] if self._recent_actions else (f"cmd:{command[:45]}" if command else f"attempt#{node.attempts}")
        self.record_attempt(node.id, act_label, norm_sig or node.last_error)

        allow_sens = bool(self.privacy_config.allow_sensitive_files)
        frames = extract_traceback_frames(output, self.paths.root, allow_sensitive=allow_sens)
        seed_paths = list(dict.fromkeys(rel for rel, _ in frames))
        failing_tests = extract_failing_test_names(output or "")
        test_map = _map_failing_tests_to_sources(
            self.paths.root,
            self.db,
            seed_paths,
            failing_tests,
            allow_sensitive=allow_sens,
        )
        mapped_targets = [(src_rel, start_ln) for _t, src_rel, _sym, start_ln, _end in test_map]
        neighbor_targets = self._collect_import_neighbors(seed_paths, output=output, allow_sensitive=allow_sens)

        w = max(4, int(self.config.envelop_window_lines))
        max_toks = max(
            100,
            int(self.envelop_max_tokens_override if self.envelop_max_tokens_override is not None else self.config.envelop_max_tokens),
        )
        blocks: list[str] = []
        used_toks = 0

        # Evidence before guesses: where the exception was raised comes first, then what the failing tests
        # point at, then import neighbours, then the remaining frames of the traceback.
        raise_sites = extract_raise_sites(output, self.paths.root, allow_sensitive=allow_sens)
        frame_files = {f[0] for f in frames}
        suspects = [
            fn for fn in (rank_functions(self.paths.root, trace) if trace else [])
            if allow_sens or not is_sensitive_path(fn.rel)
        ]
        trace_spans: dict[tuple[str, int], tuple[int, int]] = {}
        trace_targets: list[tuple[str, int]] = []
        if suspects and trace:
            for rel, lo, hi, focus in suspicious_windows(
                trace, suspects, max_functions=max(1, int(getattr(self.config, "trace_max_functions", 4)))
            ):
                trace_spans[(rel, focus)] = (lo, hi)
                trace_targets.append((rel, focus))
            max_toks += 220
        guesses = [] if trace_targets else neighbor_targets
        ordered_targets = list(
            dict.fromkeys(raise_sites[:2] + trace_targets + mapped_targets + guesses + raise_sites[2:] + frames)
        )
        for rel, lineno in ordered_targets:
            bucket = (rel, lineno // max(1, w))
            if bucket in self._enveloped_windows:
                continue
            read_w = 45 if (lineno == 1 and rel not in frame_files) else w
            exact = trace_spans.get((rel, lineno))
            res = _read_window_block(
                self.paths.root,
                rel,
                lineno,
                read_w,
                self.secret_env_vars,
                span=_enclosing_symbol_span(self.paths.root, rel, lineno) if (lineno > 1 and exact is None) else None,
                exact=exact,
            )
            if res is None:
                continue
            blk, _s, _e = res
            toks = estimate_tokens(blk)
            if blocks and used_toks + toks > max_toks:
                continue
            if not blocks and toks > max_toks + 180:
                continue
            blocks.append(blk)
            used_toks += toks
            self._enveloped_windows.add(bucket)
            self._enveloped_files.add(rel)
            tag = f"{rel}:{lineno}"
            if tag not in node.resources:
                node.resources.append(tag)

        self.db.upsert_prey_node(node.to_db_row())

        sys_hint = _SYSTEM_ESCALATION_HINTS.get((f_class, node.strategy_level)) if f_class in _SYSTEM_FAILURE_CLASSES else None
        strategy = ""
        if sys_hint:
            strategy = sys_hint
        elif self.include_strategy:
            if node.strategy_level <= 1:
                strategy = (
                    "Strategy L1 (Envelop): Inspect the attached lines and failure above, then apply a targeted "
                    "`fs.edit` or `fs.replace_lines` with `verify_command`."
                )
            elif node.strategy_level == 2:
                strategy = (
                    "Strategy L2 (Sub-problem / Docs): Previous attempt failed. Isolate the root sub-cause "
                    "(`<tarantula_prey>push: sub-goal</tarantula_prey>`), check `ctx`, or use `web` (`search` -> `read`)."
                )
            else:
                strategy = (
                    "Strategy L3 (Contain / Defer or Escalate): Repeated failures on this target. Never bypass tests "
                    "or security checks; use `<tarantula_prey>defer: blocker | workaround: temp note</tarantula_prey>` "
                    "only if another part can progress, or stop and report the exact blocker."
                )

        parts = [f"\n[PREY_ENVELOPE id={node.id} depth={node.depth} level={node.strategy_level}/3]"]
        if strategy:
            parts.append(strategy)
        hist = self._attempt_ledger.get(node.id) or []
        if node.strategy_level >= 2 and hist:
            parts.append("[PREY_HISTORY] Prior attempts on this target (do not repeat):")
            for act_txt, sig_txt in hist:
                parts.append(f"- {act_txt} -> {sig_txt}")
        if raise_sites:
            parts.append(
                "[PREY_RAISED_AT] The exception was raised at "
                + ", ".join(f"`{rel}:{ln}`" for rel, ln in raise_sites[:3])
                + " (innermost project frame of the traceback): start there."
            )
        if suspects and trace:
            parts.append(
                f"[PREY_TRACE] The harness ran the check again under a line tracer ({int(trace.get('failing') or 0)} failing, "
                f"{int(trace.get('passing') or 0)} passing test(s) compared, no model call). Functions the failing "
                "test(s) go through and passing tests mostly do not, most suspicious first:"
            )
            for fn in suspects[: max(1, int(getattr(self.config, "trace_max_functions", 4))) + 2]:
                parts.append(f"- `{fn.rel}:L{fn.first_line}-{fn.last_line}` (`{fn.name}`) score {fn.score:.2f}")
        if test_map:
            parts.append("[PREY_TEST_MAP] Failing test -> target function:")
            by_file_counts: dict[str, int] = {}
            for tname, src_rel, sym_name, start_ln, end_ln in test_map:
                by_file_counts[src_rel] = by_file_counts.get(src_rel, 0) + 1
                parts.append(f"- `{tname}` -> `{src_rel}:L{start_ln}-{end_ln}` (`{sym_name}`)")
            multi_files = [fp for fp, cnt in by_file_counts.items() if cnt >= 2]
            if multi_files:
                target_multi = multi_files[0]
                parts.append(
                    f'[PREY_MULTI_FIX] Multiple failing tests map to `{target_multi}`: fix all of them in 1 call via '
                    f'`fs(action="edit", path="{target_multi}", edits=[{{"target": "...", "replacement": "..."}}, ...], verify_command="...")`.'
                )
        if node.strategy_level >= 2:
            web_q = suggest_web_query_for_error(output, self.paths.root, self.secret_env_vars)
            if web_q:
                parts.append(f'Suggested web lookup: `web(action="search", query="{web_q}")`')
        if blocks:
            parts.extend(blocks)
        return "\n".join(parts)

    def _cmd_matches_node(self, node: PreyNode, cmd_key: str) -> bool:
        n_cmd = _cmd_key_norm(node.verify_command)
        if n_cmd:
            return bool(cmd_key) and n_cmd == cmd_key
        # Nodes without an explicit verify_command (e.g. model `push:`) match only if no sibling/parent demands a different command.
        has_other_cmd = any(
            _cmd_key_norm(x.verify_command) not in ("", cmd_key)
            for x in self._nodes
            if x.status in {"active", "open"} and x.id != node.id
        )
        return not has_other_cmd

    def on_verified_success(self, command: str = "", *, strict: bool = True) -> str | None:
        """Mark prey nodes solved ONLY when `command` matches their own `verify_command` (unless strict=False)."""
        if not self.config.enabled or not self._nodes:
            return None
        cmd_key = _cmd_key_norm(command)
        if cmd_key:
            self._last_failing_by_cmd.pop(cmd_key, None)
            self._last_ran_count_by_cmd.pop(cmd_key, None)
            self._last_test_hashes_by_cmd.pop(cmd_key, None)

        solved_any = False
        cur = self.active_node()
        if cur is not None and (
            self._cmd_matches_node(cur, cmd_key) or (not strict and cur.kind != "requirement")
        ):
            cur.status = "solved"
            cur.workaround_note = ""
            cur.updated_at = utc_now_iso()
            self.db.upsert_prey_node(cur.to_db_row())
            solved_any = True

        for n in self._nodes:
            if (
                (n.status in {"open", "active"} and (n.goal.startswith("Fix failing test: ") or n.kind == "system"))
                or (n.kind == "requirement" and n.status in {"open", "active", "solved"})
                or (not strict and n.kind != "requirement" and n.status in {"open", "active"})
            ):
                n_cmd = _cmd_key_norm(n.verify_command)
                if (
                    (not strict and n.kind != "requirement")
                    or (bool(n_cmd) and bool(cmd_key) and n_cmd == cmd_key)
                    or (not n_cmd and self._cmd_matches_node(n, cmd_key))
                ):
                    n.status = "solved"
                    n.workaround_note = ""
                    n.updated_at = utc_now_iso()
                    self.db.upsert_prey_node(n.to_db_row())
                    solved_any = True

        # If a root node only held auto-split failing-test children and none remain unresolved, solve root too.
        for n in self._nodes:
            if n.depth == 0 and n.status in {"open", "active"}:
                has_unresolved_child = any(
                    c.parent_id == n.id and c.status != "solved" for c in self._nodes
                )
                n_cmd = _cmd_key_norm(n.verify_command)
                cmd_ok = (
                    (not strict and n.kind != "requirement")
                    or ((bool(cmd_key) and n_cmd == cmd_key) if n_cmd else self._cmd_matches_node(n, cmd_key))
                )
                if not has_unresolved_child and cmd_ok:
                    n.status = "solved"
                    n.workaround_note = ""
                    n.updated_at = utc_now_iso()
                    self.db.upsert_prey_node(n.to_db_row())
                    solved_any = True

        if not solved_any:
            return None

        nxt = self._promote_next_pending()
        if nxt is not None:
            return f"[PREY_NEXT id={nxt.id} depth={nxt.depth}] Revisit remaining item: {nxt.goal}"
        return None

    def unverified_nodes(self) -> list[PreyNode]:
        """Unresolved prey sub-problems created/resumed in this turn that carry a verification requirement."""
        return [
            n
            for n in self._nodes
            if n.status in {"active", "open", "deferred"}
            and (n.turn_number == self.turn_number or self._resume_previous or n.kind == "requirement")
            and (n.status == "deferred" or bool(n.verify_command) or n.depth > 0 or n.kind == "requirement")
        ]

    def finalize_turn(self) -> None:
        """Park leftover auto-created open/active prey nodes as `stale` so the next unrelated turn starts clean."""
        for n in self._nodes:
            if n.status in {"active", "open"}:
                n.status = "stale"
                n.updated_at = utc_now_iso()
                self.db.upsert_prey_node(n.to_db_row())

    _CARRYOVER_STOPWORDS = frozenset({
        "the", "and", "for", "with", "from", "this", "that", "fix", "file", "code", "test", "tests",
        "work", "done", "item", "still", "run", "make", "into", "only", "what", "does", "explain",
        "show", "finish", "now", "please", "update", "les", "des", "dans", "pour", "avec", "sur",
    })

    _CARRYOVER_QUESTION_PREFIXES = (
        "explain ", "what ", "why ", "how ", "who ", "where ", "when ",
        "describe ", "list ", "show ", "tell me ", "explique", "pourquoi ", "comment ", "quel",
    )

    def _carryover_matches_request(self, node: PreyNode) -> bool:
        q_low = (self.user_request or "").strip().lower()
        if not q_low:
            return False
        if (q_low.endswith("?") or q_low.startswith(self._CARRYOVER_QUESTION_PREFIXES)) and not any(
            kw in q_low for kw in ("finish", "resume", "revisit", "complete", "solve")
        ):
            return False
        req_toks = {
            t for t in re.findall(r"[A-Za-z0-9_]{3,}", q_low)
            if t not in self._CARRYOVER_STOPWORDS
        }
        blob = f"{node.goal} {node.workaround_note} {node.last_error} {' '.join(node.resources)}".lower()
        goal_toks = {
            t for t in re.findall(r"[A-Za-z0-9_]{3,}", blob)
            if t not in self._CARRYOVER_STOPWORDS
        }
        return len(req_toks & goal_toks) >= 1

    def deferred_goals(self) -> list[str]:
        active_def = [
            (f"{n.goal} ({n.workaround_note})" if n.workaround_note else n.goal)
            for n in self._nodes
            if n.status == "deferred"
        ]
        for n in self._carryover_deferred:
            if self._carryover_matches_request(n):
                active_def.append(f"{n.goal} ({n.workaround_note})" if n.workaround_note else n.goal)
        return active_def

    def has_pending_revisit(self) -> bool:
        return any(n.status in {"deferred", "open"} or (n.status == "active" and n.depth > 0) for n in self._nodes)

    def pending_revisit_summary(self) -> str:
        pending = [n for n in self._nodes if n.status != "solved"]
        if not pending:
            return ""
        lines = ["[PREY_REVISIT] Unresolved or deferred sub-problems remain:"]
        for n in pending:
            note = f" (workaround: {n.workaround_note})" if n.workaround_note else ""
            lines.append(f"- `{n.id}` [{n.status} d={n.depth}]: {n.goal}{note}")
        lines.append(
            "Resolve them and verify (mark finished via `<tarantula_prey>solve: ...</tarantula_prey>`), "
            "or explain plainly why they remain open."
        )
        return "\n".join(lines)

    def render_active_context(self) -> str:
        """Compact prey stack: active nodes plus 1-line reminders for any earlier deferred items."""
        if not self.config.enabled:
            return ""
        pending = [n for n in self._nodes if n.status != "solved"]
        carry = list(self._carryover_deferred)
        if not pending and not carry:
            return ""
        lines = ["## Active Tarantula Prey Stack"]
        for n in pending[: self.config.max_nodes]:
            extra = f" | last_err={n.last_error[:90]}" if n.last_error else ""
            wk = f" | workaround={n.workaround_note[:80]}" if n.workaround_note else ""
            lines.append(f"- `{n.id}` [{n.status} d={n.depth} L{n.strategy_level}/3]: {n.goal}{extra}{wk}")
        for n in carry[:2]:
            wk = f" | workaround={n.workaround_note[:80]}" if n.workaround_note else ""
            lines.append(
                f"- `{n.id}` [deferred earlier]: {n.goal}{wk} "
                "(use --resume-prey to revisit or `spider prey clear --deferred`)"
            )
        return "\n".join(lines)
