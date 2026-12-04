"""Token-efficient 5-tool agent loop with Plan-Execute-Verify, syntax guard, UUID tracking & inline summary."""

from __future__ import annotations

import ast
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import (
    SpiderConfig,
    SpiderPaths,
    build_bwrap_argv,
    build_child_env,
    bwrap_status,
    is_sensitive_path,
    norm_rel,
    readonly_sandbox_mode,
    scrub_secrets,
)
from .db import SpiderDB
from .graph import ContextPacker, _extract_file_skeleton, is_mcp_relevant_to_query, suggest_verify_command
from .indexer import SpiderIndexer
from .llm import LLMProvider, LLMToolCall, PIIRedactingProvider
from .markdown_store import TurnSummaryCard
from .mcp_bridge import MCPBridge, MCPBridgeError
from .memory import (
    INLINE_PAIR_INSTRUCTION,
    CompactionManager,
    GlobalCompactResult,
    ThemeMemoryManager,
    extract_error_signature,
    extract_inline_pair,
    extract_inline_plan,
    extract_next_step,
)
from .skills import SkillWeaver
from .mutant import MutantEngine, extract_tarantula_mutant
from .pii import MODEL_NOTICE
from .prey_team import PreyTeam, RolePolicy, TeamResult
from .prey_trace import TRACER_SOURCE, build_trace_command, load_trace
from .prey import (
    _SYSTEM_FAILURE_CLASSES,
    PreyEngine,
    _is_test_path,
    classify_exec_failure,
    extract_failing_test_names,
    extract_tarantula_prey,
    is_test_guard_path,
    scan_test_files,
    test_files_changed_since,
)
from .scaffold import (
    PROMPT_STANDARD as _SYSTEM_PROMPT,
    ModelScaffoldTracker,
    TurnDisciplineMetrics,
    just_in_time_hint,
)
from .timeline import TimelineManager, terminate_process_group
from .tokens import estimate_cost_usd, estimate_tokens, truncate_to_budget
from .tool_tracker import (
    ToolExecutionRecord,
    ToolExecutionTracker,
    format_tool_envelope,
    parse_tool_envelope,
)
from .web_search import WebTool, WebToolError

COMPACT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "plan",
            "description": "Declare a concise 2-5 step execution plan and verify_command before editing files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Ordered 2-5 short steps",
                    },
                    "verify_command": {
                        "type": "string",
                        "description": "Command to verify edits (e.g. python3 -m unittest ...)",
                    },
                    "requirements": {
                        "type": "array",
                        "description": "Optional verifiable requirements [{goal, probe, replayable}] re-checked at turn end if stale",
                        "items": {
                            "type": "object",
                            "properties": {
                                "goal": {"type": "string"},
                                "probe": {"type": "string"},
                                "replayable": {"type": "boolean"},
                            },
                        },
                    },
                },
                "required": ["steps", "verify_command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ctx",
            "description": "Query the knowledge graph (themes, working methods, errors, linked files).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Query or keywords"},
                    "file": {"type": "string", "description": "Optional focus file path"},
                    "skill": {"type": "string", "description": "Optional skill slug to load sections on demand"},
                    "budget": {"type": "integer", "description": "Token budget (default 1200)"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fs",
            "description": (
                "Targeted file ops: read, edit, replace_lines, write, search, rollback. "
                "Pass verify_command on edit/replace_lines/write to edit+verify in 1 call (bypasses plan gate)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["read", "edit", "replace_lines", "write", "search", "rollback"],
                    },
                    "path": {"type": "string", "description": "Relative file path"},
                    "start_line": {"type": "integer", "description": "1-based start line (read/replace_lines)"},
                    "end_line": {
                        "type": "integer",
                        "description": "1-based end line (read/replace_lines); when replacing, defaults to start_line",
                    },
                    "target": {"type": "string", "description": "Exact existing text to replace (edit)"},
                    "replacement": {
                        "type": "string",
                        "description": "New text replacing target or lines (edit/replace_lines)",
                    },
                    "edits": {
                        "type": "array",
                        "description": "Optional list of {target, replacement} patches applied atomically in 1 edit call",
                        "items": {
                            "type": "object",
                            "properties": {
                                "target": {"type": "string"},
                                "replacement": {"type": "string"},
                            },
                        },
                    },
                    "content": {"type": "string", "description": "Full file content (write)"},
                    "pattern": {"type": "string", "description": "Regex pattern (search)"},
                    "occurrence": {"type": "integer", "description": "Which match to replace when target appears several times (edit)"},
                    "replace_all": {"type": "boolean", "description": "Replace every match of target (edit)"},
                    "allow_empty": {"type": "boolean", "description": "Allow write to empty an existing file"},
                    "verify_command": {
                        "type": "string",
                        "description": "Optional shell command to run right after edit/replace_lines/write",
                    },
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "exec",
            "description": "Execute a shell command in the workspace (bounded output, auto error detection).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to run"},
                    "timeout": {"type": "integer", "description": "Timeout in seconds (default 120, max 900)"},
                    "background": {
                        "type": "boolean",
                        "description": "Start in background (tracked in 4D timeline; reaped on rewind/rollback/turn end)",
                    },
                    "keep": {
                        "type": "boolean",
                        "description": "Keep background process running after turn ends (requires --allow-kept-processes or open profile)",
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mcp",
            "description": "Single unified MCP tool (call|find|list|schema|refresh). Pass arguments to find or bare tool name to call for 1-pass auto-resolve+exec.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["call", "find", "list", "schema", "refresh"],
                    },
                    "target": {"type": "string", "description": "<server>.<tool>, bare tool name, or <server>"},
                    "query": {"type": "string", "description": "Search query for find/auto-resolve"},
                    "arguments": {"type": "object", "description": "JSON arguments for immediate execution"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web",
            "description": "Token-efficient web lookup: search (top 5 snippets) or read (paragraphs+code BM25).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["search", "read"]},
                    "query": {"type": "string", "description": "Search query or BM25 page focus query"},
                    "url": {"type": "string", "description": "Public http/https URL for action=read"},
                },
                "required": ["action"],
            },
        },
    },
]

_PERSIST_RULE = (
    "\n8. Carry the task through. A missing interpreter, compiler or package is not a blocker: install it, or reach the "
    "goal another way. Give installs and builds a longer `timeout`. Stop early only when no tool can move forward, "
    "and leave your best working result in place."
)

_BLOCKED_PIVOT_PROMPT = (
    "\n[BLOCKED_PIVOT] Repeated blocked or failing attempts detected. Pause and pivot:\n"
    "1. Check if an existing project helper, stdlib feature, or MCP tool already solves this (do not write redundant code).\n"
    "2. List 2-3 simpler alternative approaches or safe workarounds (never bypass tests or security checks).\n"
    "3. If stuck on an external API or unknown error, use `web` (`search` -> `read`).\n"
    "4. Choose the lightest viable option and declare `<spider_next>...</spider_next>`."
)

_ACTION_REQUEST_RE = re.compile(
    r"\b(fix|update|set|edit|modify|change|implement|create|add|remove|delete|refactor|run|verify|test|unittest|pytest|call"
    r"|write|build|compile|install|configure|start|launch|serve|deploy|generate|make|convert|migrate|repair|optimi[sz]e"
    r"|[ée]cri[st]|[ée]crire|installe[rz]?|configure[rz]?|d[ée]marre[rz]?|compile[rz]?|g[ée]n[èe]re[rz]?|r[ée]pare[rz]?|optimise[rz]?"
    r"|corrige[rz]?|modifie[rz]?|change[rz]?|ajoute[rz]?|supprime[rz]?|cr[ée]e[rz]?|impl[ée]mente[rz]?|remplace[rz]?"
    r"|renomme[rz]?|lance[rz]?|ex[ée]cute[rz]?|teste[rz]?|v[ée]rifie[rz]?|mets|mettre)\b|mcp tool",
    re.IGNORECASE,
)
_QUESTION_PREFIXES = (
    "what ", "why ", "how ", "explain ", "briefly inspect", "summarize ", "list ",
    "que ", "qu'", "quel", "pourquoi ", "comment ", "explique", "résume", "resume", "liste ", "décris", "decris",
)
_VERIFY_REQUEST_RE = re.compile(
    r"\b(test|tests|unittest|pytest|verify|validate|check|run|pass|passes|passing)\b",
    re.IGNORECASE,
)
_LINE_NUM_PREFIX_RE = re.compile(r"^\s*\d+:\s?")
_REGEX_META = frozenset("\\.^$*+?{}[]|()")
_NOT_FOUND_RE = re.compile(r"(?:^|\n)[^\n]*?:\s*([A-Za-z0-9_./+-]+): (?:command )?not found")

# Runs in a separate interpreter so that a catastrophic regex can be stopped: `re` cannot be
# interrupted from inside the process. It only reads the files it is given and prints matches.
_SEARCH_WORKER = r"""
import json, re, sys
task = json.load(sys.stdin)
rx = re.compile(task["pattern"])
out = []
for path, rel in task["files"]:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for idx, ln in enumerate(fh.read().splitlines(), start=1):
                if rx.search(ln):
                    out.append(f"{rel}:{idx}: {ln.strip()[:140]}")
                    if len(out) >= task["limit"]:
                        break
    except OSError:
        continue
    if len(out) >= task["limit"]:
        break
json.dump(out, sys.stdout)
"""


_TEST_EDIT_DENY_RE = re.compile(
    r"(?i)\b(?:not|don'?t|do\s+not|never|without|sans|ne\s+pas|pas|ni|aucun)\b[^.\n]{0,30}\b(?:the\s+)?tests?\b"
)
_TEST_EDIT_ALLOW_RE = re.compile(
    r"(?i)\b(?:add|write|create|update|edit|modify|refactor|remove|delete|implement|expand|rewrite|adapt|port|migrate|"
    r"ajout\w*|écri\w*|cré\w*|modifi\w*|supprim\w*|corrig\w*|complèt\w*|adapte[rz]?|"
    r"(?:mets?|mettre|mettez)\s+à\s+jour)\s+"
    r"(?:(?:a|an|new|more|missing|the|all|un|une|des|les?)\s+){0,2}"
    r"(?:(?:unit|integration|regression)\s+)?(?:tests?|specs?|test\s+cases?|test_[\w./-]+|[\w./-]+_test\.\w+)\b"
    r"|\b(?:tests?|specs?)\b[^.?!\n]{0,60}\b(?:updated|rewritten|changed|modified|added|removed|adapted)\b"
)


def _request_allows_test_edit(user_request: str) -> bool:
    q = user_request or ""
    if _TEST_EDIT_DENY_RE.search(q):
        return False
    return bool(_TEST_EDIT_ALLOW_RE.search(q))


def _request_requires_action(user_request: str) -> bool:
    q = (user_request or "").strip().lower()
    if not q:
        return False
    if "without editing" in q or "do not edit" in q or "don't edit" in q:
        return False
    if q.endswith("?") or q.startswith(_QUESTION_PREFIXES):
        return False
    return bool(_ACTION_REQUEST_RE.search(q))


def _request_mentions_verify(user_request: str) -> bool:
    return bool(_VERIFY_REQUEST_RE.search(user_request or ""))


def _bwrap_status() -> tuple[str | None, str]:
    """`(path to a working bwrap, '')` or `(None, reason)`. Delegates to shared config probe."""
    return bwrap_status()


_TRIVIAL_CMD_RE = re.compile(
    r"^\s*(?:true|:|exit\s+0|pwd|echo\b.*|printf\b.*|ls\b.*|cat\b.*|sleep\b.*)\s*$", re.IGNORECASE
)

# A lone `&` (not `&&`, `>&`, `&>`, `|&`): the command puts a job in the background.
_BACKGROUND_JOB_RE = re.compile(r"(?<![&>|<])&(?![&>])|\b(?:nohup|setsid|disown)\b")
_THREADS_CUT_NOTE = (
    "[THREADS_CUT] This command left a process in the background; it was stopped when the command returned "
    "(leftover processes are always cut). To run a server or a watcher, call `exec` again with `background: true`; "
    "add `keep: true` only if it must stay up after your answer."
)


def _group_has_members(pgid: int) -> bool:
    """True when a process group still has a live member (signal 0 probes without touching it)."""
    if pgid <= 0 or not hasattr(os, "killpg"):
        return False
    try:
        os.killpg(pgid, 0)
    except OSError:
        return False
    return True


_REDIRECT_TAIL_RE = re.compile(r"(?:\s+(?:[0-9]*>{1,2}\s*&?[\w./-]+|[0-9]*>&[0-9-]+|&>{1,2}\s*[\w./-]+))+\s*$")
# The final answer itself says the work is not done.
_UNFINISHED_RE = re.compile(
    r"\bremaining work\b|\bstill (?:fails?|failing|exceeds?|broken|missing|not)\b|\bnot yet (?:met|done|passing|implemented|complete|working)\b"
    r"|\bdoes(?:n't| not) (?:yet )?(?:meet|pass|satisfy|work)\b|\bexceed(?:s|ing)? (?:the )?(?:limit|maximum|max\w*|threshold)"
    r"|\bmargins? (?:are|is) thin\b|\bclose to (?:its|their|the) limits?\b|\bcould not (?:finish|complete)\b|\bneeds? (?:more|further) work\b"
    r"|\breste à faire\b|\bn'est pas (?:encore )?(?:terminé|atteint|satisfait)\b|\bil reste\b",
    re.IGNORECASE,
)
_ASKS_USER_RE = re.compile(
    r"\bif you(?:'d| would) like\b|\bwould you like me to\b|\bdo you want me to\b|\bshall i\b"
    r"|\bshould i (?:continue|proceed|go ahead|keep going)\b|\blet me know (?:if|whether|how|which)\b"
    r"|\bi can (?:attempt|try|do|continue with) (?:that|this|it)(?: next)?\b|\bwant me to\b"
    r"|\bvoulez-vous que\b|\bsouhaitez-vous\b|\bdois-je\b|\bdites-moi si\b",
    re.IGNORECASE,
)
_IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
_IMAGE_MAX_BYTES = 3_000_000
_PROBED_TOOLS = (
    "python3", "python", "pip", "pip3", "gcc", "g++", "make", "cmake", "node", "npm", "cargo", "rustc",
    "go", "java", "git", "curl", "wget", "sqlite3", "jq", "bc", "strings", "file", "unzip", "tmux",
    "pdflatex", "apt-get", "apk", "dnf",
)


def _shell_segments(cmd: str) -> list[tuple[str, str]]:
    """Split a shell command on `&&`, `||`, `;`, `|`, `&` and newlines found outside quotes.

    Returns (segment, operator that follows it), the last operator being "". Redirections such as
    `2>&1` or `&>file` are not operators.
    """
    segments: list[tuple[str, str]] = []
    buf: list[str] = []
    quote = ""
    i, n = 0, len(cmd)

    def close(op: str) -> None:
        text = "".join(buf).strip()
        if text or op:
            segments.append((text, op))
        buf.clear()

    while i < n:
        ch = cmd[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(cmd[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
        elif ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(cmd[i + 1])
            i += 1
        elif cmd[i : i + 2] in ("&&", "||"):
            close(cmd[i : i + 2])
            i += 1
        elif ch in ";\n":
            close(";")
        elif ch == "|":
            close("|")
            if cmd[i : i + 2] == "|&":
                i += 1
        elif ch == "&":
            prev = buf[-1] if buf else ""
            nxt = cmd[i + 1] if i + 1 < n else ""
            if prev in "<>" or nxt == ">":
                buf.append(ch)
            else:
                close("&")
        else:
            buf.append(ch)
        i += 1
    close("")
    return [(text, op) for text, op in segments if text]


def _check_core(cmd: str, is_check: Any) -> tuple[str, bool]:
    """(the check alone, hidden?) for a command that contains a check."""
    segments = _shell_segments(cmd)
    index = max((i for i, (text, _) in enumerate(segments) if is_check(text)), default=-1)
    if index < 0:
        return (cmd or "").strip(), False
    parts = [f"{text};" if op == ";" else f"{text} {op}" for text, op in segments[:index]]
    core = " ".join([*parts, segments[index][0]]).strip()
    op_after = segments[index][1]
    hidden = op_after in {"|", "||", "&"} or (op_after == ";" and index < len(segments) - 1)
    return core, hidden


_REFUSAL_MARKS = ("[BLOCKED_BY_POLICY]", "[DENIED_BY_USER]", "[CONFIRMATION_REQUIRED]", "[ROLE_DENIED]", "Error exec")
_NOT_CUTTABLE_RE = re.compile(r"<<|\$\(|`|[(){}]|\n")


def _was_refused(output: str) -> bool:
    return (output or "").lstrip().startswith(_REFUSAL_MARKS)


def _check_key(core: str) -> str:
    """Identity of a check: the same check with or without `2>&1` or `> /dev/null` is one check."""
    return _cmd_key(_REDIRECT_TAIL_RE.sub("", core or ""))


def _output_tail(text: str, lines: int = 25, chars: int = 2400) -> str:
    kept = "\n".join((text or "").strip().splitlines()[-lines:])
    return kept[-chars:]


_WEB_SKIP_DIRS = frozenset({
    ".spider", ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "node_modules", ".venv", "venv", ".tox", ".hg", ".svn",
})
_WEB_MAX_ENTRIES = 20_000
_WEB_MAX_SECONDS = 0.5
_WEB_CAPPED = "\x00capped"


def _web_state(root: Path) -> dict[str, tuple[int, int]]:
    """Size and modification time of the project's files, to see whether a shell command moved the web."""
    state: dict[str, tuple[int, int]] = {}
    stack = [str(root)]
    base = len(str(root)) + 1
    seen = 0
    deadline = time.monotonic() + _WEB_MAX_SECONDS
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    seen += 1
                    if seen > _WEB_MAX_ENTRIES or time.monotonic() > deadline:
                        state[_WEB_CAPPED] = (0, 0)
                        return state
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name not in _WEB_SKIP_DIRS:
                                stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False) and not entry.name.endswith(".pyc"):
                            info = entry.stat(follow_symlinks=False)
                            state[entry.path[base:]] = (info.st_size, info.st_mtime_ns)
                    except OSError:
                        continue
        except OSError:
            continue
    return state


def _web_changes(before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]) -> list[str]:
    """Project files created, rewritten or deleted between two states, in a stable order."""
    if _WEB_CAPPED in before or _WEB_CAPPED in after:
        return ["*"] if before != after else []
    changed = [path for path, sig in after.items() if before.get(path) != sig]
    changed += [path for path in before if path not in after]
    return sorted(set(changed))


# `check 2>&1` and `check > out.txt 2>&1` are the same check as `check`: where its output goes changes
# neither what it tests nor its exit status. Only redirections at the very end are dropped.
_TRAILING_REDIRECT_RE = re.compile(r"(?:\s+(?:\d*>&\d+|&>>?\s*\S+|\d*>>?\s*[^\s|;&]+))+\s*$")


def _cmd_key(cmd: str) -> str:
    """Whitespace-insensitive identity of a shell command."""
    return _TRAILING_REDIRECT_RE.sub("", " ".join((cmd or "").split()))


def _first_mask(cmd: str) -> tuple[str, int]:
    """First shell operator outside quotes that hides the exit status of what precedes it, with its position."""
    quote = ""
    i, n = 0, len(cmd or "")
    while i < n:
        ch = cmd[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "\\" and i + 1 < n:
            i += 2
            continue
        elif ch == "\n":
            if cmd[i + 1 :].strip():
                return "newline", i
        elif ch == ";":
            return ";", i
        elif ch == "|":
            return ("||" if cmd[i + 1 : i + 2] == "|" else "|"), i
        elif ch == "&":
            nxt, prev = cmd[i + 1 : i + 2], cmd[i - 1 : i] if i else ""
            if nxt == "&":
                i += 2
                continue
            if prev != ">" and nxt != ">":  # not `2>&1`, `>&2`, `&>file`
                return "&", i
        i += 1
    return "", -1


def _exit_code_masked(cmd: str) -> str:
    """Return the shell operator that hides a check's exit status in `cmd`, or "" when none does.

    `pytest | tail -5` exits with the status of `tail`; `pytest; echo done` and `pytest || true` always
    succeed; `pytest &` returns at once. A command built that way succeeds whatever the tests say, so
    it proves nothing. `a && b`, redirections (`2>&1`, `> file`) and anything inside quotes are fine.
    """
    return _first_mask(cmd)[0]


def _unmasked_head(cmd: str) -> str:
    """What comes before the operator that hides the status: `pytest 2>&1` for `pytest 2>&1 | tail -5`."""
    op, pos = _first_mask(cmd)
    return (cmd[:pos].strip() if op else "")


def _and_segments(cmd: str) -> list[str]:
    """Split `a && b && c` on the `&&` that are outside quotes. `&&` keeps a failure visible, so each part counts."""
    parts: list[str] = []
    quote, start, i, n = "", 0, 0, len(cmd or "")
    while i < n:
        ch = cmd[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "\\" and i + 1 < n:
            i += 2
            continue
        elif ch == "&" and cmd[i + 1 : i + 2] == "&":
            parts.append(cmd[start:i])
            i += 2
            start = i
            continue
        i += 1
    parts.append(cmd[start:])
    return [p.strip() for p in parts if p.strip()]


def _simple_commands(cmd: str) -> list[str]:
    """Every simple command of a shell line, split on `|`, `||`, `;`, `&`, newlines and `&&` outside quotes."""
    out: list[str] = []
    rest = cmd or ""
    while rest:
        op, pos = _first_mask(rest)
        if not op:
            out.extend(_and_segments(rest))
            break
        out.extend(_and_segments(rest[:pos]))
        rest = rest[pos + (1 if op in {"newline", ";", "|", "&"} else len(op)) :]
    return [c for c in out if c]


# Commands that only look: when one of them exits non-zero, that is an answer (the server is not up yet,
# the module is not installed, the pattern is not there), not a failed attempt.
_PROBE_WORDS = frozenset({
    "cd", "pwd", "ls", "cat", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "which", "type",
    "pgrep", "ps", "test", "[", "stat", "file", "echo", "printf", "printenv", "id", "whoami", "uname",
    "df", "du", "cut", "tr", "lsof", "ss", "netstat", "sleep", "true", "readlink",
    "realpath", "basename", "dirname", "tree", "diff", "cmp", "md5sum", "sha256sum", "nproc", "free", "getent", "jq",
    "column",
})
_PROBE_GIT = frozenset({"status", "log", "diff", "show", "branch", "remote", "rev-parse", "ls-files", "describe", "blame"})
_PROBE_PIP = frozenset({"list", "show", "freeze", "--version", "-V", "index", "check"})
_PROBE_PY_IMPORT_RE = re.compile(
    r"""^\S*python[\d.]*\s+-c\s+(["'])\s*import\s+[\w., ]+(?:\s*;\s*print\((?:[^()]|\([^()]*\))*\))?\s*;?\s*\1$"""
)
_PROBE_WRITE_REDIRECT_RE = re.compile(r"(?<![0-9&])(?:[12]?>>?|&>>?)\s*(?!/dev/null\b|&[12]\b)\S")
_PROBE_PREFIX_RE = re.compile(r"^(?:(?:[A-Za-z_][A-Za-z0-9_]*=\S*|timeout\s+\d+\S*|time)\s+)+")
_CURL_ACTS_RE = re.compile(
    r"(?:^|\s)(?:-X\s*(?!GET\b|HEAD\b)\w+|--request\b|-d\b|--data\S*|-T\b|--upload-file\b|-F\b|--form\b|-O\b|--remote-name\b)"
)
_CURL_OUT_RE = re.compile(r"(?:^|\s)(?:-o|--output)\s+(?!/dev/null\b)\S")


def _is_probe_simple(cmd: str) -> bool:
    cmd = _PROBE_PREFIX_RE.sub("", cmd.strip())
    if not cmd or _PROBE_WRITE_REDIRECT_RE.search(cmd):
        return False
    if _PROBE_PY_IMPORT_RE.match(_TRAILING_REDIRECT_RE.sub("", cmd)):
        return True
    try:
        words = shlex.split(cmd)
    except ValueError:
        return False
    if not words:
        return False
    head = words[0].rsplit("/", 1)[-1]
    rest = words[1:]
    if head == "curl":
        return not (_CURL_ACTS_RE.search(cmd) or _CURL_OUT_RE.search(cmd))
    if head == "git":
        return bool(rest) and rest[0] in _PROBE_GIT
    if head in {"pip", "pip3"}:
        return bool(rest) and rest[0] in _PROBE_PIP
    if head in {"systemctl"}:
        return bool(rest) and rest[0] in {"status", "is-active", "is-enabled", "list-units"}
    if head == "service":
        return len(rest) >= 2 and rest[1] == "status"
    if head == "sed":
        return "-n" in rest and not any(w.startswith("-i") or w == "--in-place" for w in rest)
    if head == "find":
        return not any(w in {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls"} for w in rest)
    if head in {"env", "hostname", "date"}:
        return not rest or (head == "date" and all(w.startswith(("+", "-u", "--utc", "-I", "-R")) for w in rest))
    if head == "command":
        return bool(rest) and rest[0] in {"-v", "-V"}
    if head == "sort":
        return not any(w == "-o" or w.startswith("--output") for w in rest)
    if head == "uniq":
        return sum(1 for w in rest if not w.startswith("-")) <= 1
    if re.fullmatch(r"python[\d.]*|node|npm|go|cargo|rustc|gcc|java|ruby|uv", head):
        return rest in (["--version"], ["-V"], ["version"], ["-v"])
    return head in _PROBE_WORDS


def _is_probe_command(cmd: str) -> bool:
    """True when every simple command of the line only looks at things and writes no file."""
    line = cmd or ""
    if "$(" in line or "`" in line or "<(" in line or ">(" in line:
        return False
    parts = _simple_commands(line)
    return bool(parts) and all(_is_probe_simple(part) for part in parts)


def _is_trivial_command(cmd: str) -> bool:
    """`true`, `echo ok`, `ls`...: commands that succeed whatever the state of the code."""
    return not _cmd_key(cmd) or bool(_TRIVIAL_CMD_RE.match(cmd))


def _strip_copied_line_numbers(lines: list[str], orig_lines: list[str]) -> list[str]:
    non_empty = [ln for ln in lines if ln.strip()]
    non_empty_orig = [ln for ln in orig_lines if ln.strip()]
    if not non_empty:
        return lines
    if non_empty_orig and all(_LINE_NUM_PREFIX_RE.match(ln) for ln in non_empty_orig):
        return lines
    if all(_LINE_NUM_PREFIX_RE.match(ln) for ln in non_empty):
        return [_LINE_NUM_PREFIX_RE.sub("", ln, count=1) for ln in lines]
    return lines


def _fuzzy_replace_unique(original: str, needle: str, replacement: str) -> str | None:
    """Whitespace-tolerant single-match replacement when exact `needle` fails on indentation/EOL spaces."""
    orig_lines = original.splitlines(keepends=True)
    needle_lines = _strip_copied_line_numbers(needle.splitlines(), orig_lines)
    if not needle_lines or len(needle_lines) > len(orig_lines):
        return None

    repl_lines = replacement.splitlines()
    stripped_repl = _strip_copied_line_numbers(repl_lines, orig_lines)
    clean_replacement = "\n".join(stripped_repl) if stripped_repl != repl_lines else replacement

    offsets = [0]
    for ln in orig_lines:
        offsets.append(offsets[-1] + len(ln))

    n = len(needle_lines)
    for strict_indent in (True, False):
        matches: list[int] = []
        target_norm = [x.rstrip() if strict_indent else x.strip() for x in needle_lines]
        if not any(target_norm):
            continue
        for i in range(len(orig_lines) - n + 1):
            window = [
                orig_lines[i + k].rstrip("\r\n").rstrip()
                if strict_indent
                else orig_lines[i + k].strip()
                for k in range(n)
            ]
            if window == target_norm:
                matches.append(i)
        if len(matches) == 1:
            pos = matches[0]
            start_off = offsets[pos]
            end_off = offsets[pos + n]
            repl = clean_replacement
            if not strict_indent and n == 1 and "\n" not in repl and repl and not repl[0].isspace():
                indent_m = re.match(r"^[ \t]*", orig_lines[pos])
                if indent_m:
                    repl = indent_m.group(0) + repl
            if orig_lines[pos + n - 1].endswith("\n") and repl and not repl.endswith("\n"):
                repl += "\n"
            return original[:start_off] + repl + original[end_off:]
    return None


@dataclass(slots=True)
class TurnResult:
    """Outcome of a single user <-> agent turn."""

    turn_number: int
    reply: str
    summary_card: TurnSummaryCard
    files_touched: list[str] = field(default_factory=list)
    active_themes: list[str] = field(default_factory=list)
    learned_errors: list[str] = field(default_factory=list)
    tool_executions: list[ToolExecutionRecord] = field(default_factory=list)
    plan: dict[str, Any] | None = None
    next_step: str | None = None
    rewinds: int = 0
    processes_reaped: list[int] = field(default_factory=list)
    processes_kept: list[int] = field(default_factory=list)
    global_compacted: GlobalCompactResult | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_saved_est: int = 0
    pii_redacted_count: int = 0
    # False when files were edited and no real check passed afterwards, or when the last check that
    # ran is still failing at the end of the turn (see `failing_check`).
    verified: bool = True
    unverified_files: list[str] = field(default_factory=list)
    failing_check: str = ""  # the check command that failed last with no later passing run, or ""
    harness_rerun: str = ""  # "" if not rerun at turn end, or "passed" / "failed" / "skipped"
    tests_modified: list[str] = field(default_factory=list)
    tests_changed: list[str] = field(default_factory=list)
    scaffold_tier: str = "standard"
    prey_nodes_count: int = 0
    deferred_prey: list[str] = field(default_factory=list)
    mutant_task_type: str = ""
    mutant_events: list[str] = field(default_factory=list)
    trace_events: list[dict[str, Any]] = field(default_factory=list)
    # Set when a Prey team was convened in this turn: its status, sessions, files and model calls.
    team: dict[str, Any] | None = None
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0


def _changed_excerpt(old_text: str, new_text: str, context: int = 2, max_lines: int = 14) -> str:
    """Numbered lines of `new_text` around the changed block: the model sees the file as it is now."""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    limit = min(len(old_lines), len(new_lines))
    first = 0
    while first < limit and old_lines[first] == new_lines[first]:
        first += 1
    tail = 0
    while tail < limit - first and old_lines[-1 - tail] == new_lines[-1 - tail]:
        tail += 1
    last = max(len(new_lines) - tail, first + 1)  # exclusive end of the changed block
    start = max(0, first - context)
    full_end = min(len(new_lines), last + context)
    end = min(full_end, start + max_lines)
    if start >= end:
        return ""
    body = "\n".join(f"{i}: {new_lines[i - 1]}" for i in range(start + 1, end + 1))
    more = "\n..." if end < full_end else ""
    return f"Lines {start + 1}-{end} now read:\n{body}{more}"


def _load_text(path: Path) -> tuple[str, str]:
    """Return `(text, newline)` without guessing: raises ValueError when the file is not valid UTF-8.

    A file that uses CRLF everywhere is handed over with LF only (so the model's `\n` matches) and
    written back with CRLF by `_atomic_write_text`.
    """
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"`{path.name}` is not valid UTF-8 (byte offset {exc.start}); it was left untouched"
        ) from exc
    if "\r\n" in text and "\n" not in text.replace("\r\n", ""):
        return text.replace("\r\n", "\n"), "\r\n"
    return text, "\n"


def _atomic_write_text(path: Path, text: str, newline: str = "\n") -> None:
    """Write through a temp file + rename so a crash never leaves a half-written file."""
    data = (text.replace("\n", "\r\n") if newline == "\r\n" else text).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".spider-tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if path.exists():
            shutil.copymode(path, tmp_name)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _match_lines(text: str, needle: str, limit: int = 6) -> list[int]:
    """1-based line numbers where `needle` starts (first `limit` matches)."""
    out: list[int] = []
    pos = text.find(needle)
    while pos != -1 and len(out) < limit:
        out.append(text.count("\n", 0, pos) + 1)
        pos = text.find(needle, pos + 1)
    return out


def _check_syntax(path: Path, content: str) -> str | None:
    """Zero-token syntax validation for Python, JSON, and TOML files before writing."""
    ext = path.suffix.lower()
    if ext == ".py":
        try:
            ast.parse(content, filename=str(path))
        except SyntaxError as exc:
            return f"SyntaxError at line {exc.lineno}: {exc.msg}"
    elif ext == ".json":
        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            return f"JSONDecodeError at line {exc.lineno}: {exc.msg}"
    elif ext == ".toml":
        try:
            tomllib.loads(content)
        except tomllib.TOMLDecodeError as exc:
            return f"TOMLDecodeError: {exc}"
    return None


class SpiderAgent:
    """Orchestrates Plan-Execute-Verify, UUID tracking, self-improvement, and inline compaction."""

    def __init__(
        self,
        paths: SpiderPaths,
        db: SpiderDB,
        config: SpiderConfig,
        provider: LLMProvider,
        auto_sync_before_turn: bool = True,
        confirm_exec: Callable[[str], bool] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        resume_prey: bool = False,
        interactive: bool = True,
    ) -> None:
        self.paths = paths
        self.db = db
        self.config = config
        self.provider = provider
        self.auto_sync_before_turn = auto_sync_before_turn
        self.confirm_exec = confirm_exec  # asked before a command when `[exec].confirm = true`
        self.on_event = on_event  # called with each tool event, so a UI can show progress
        self.resume_prey = bool(resume_prey)
        self.interactive = bool(interactive)
        self._pending_images: list[dict[str, str]] = []
        self._env_card: str | None = None
        self._warned_unsandboxed = False
        self._moved_unlisted = False
        # Set while a Prey team role session runs: the tools below consult it before acting.
        self._role: RolePolicy | None = None
        self._mcp_session_active = False
        self.indexer = SpiderIndexer()
        self.packer = ContextPacker()
        self.theme_memory = ThemeMemoryManager()
        self.compaction = CompactionManager()
        self.mcp = MCPBridge(paths, db, config)
        self.scaffold = ModelScaffoldTracker()

    def _model_key(self) -> str:
        inner = getattr(self.provider, "inner", self.provider)
        cfg = getattr(inner, "config", None)
        kind = str(
            getattr(inner, "kind", "")
            or getattr(cfg, "kind", "")
            or getattr(inner, "name", "")
            or "unknown"
        ).strip().lower()
        model = str(getattr(inner, "model", "") or getattr(cfg, "model", "") or "unknown").strip()
        return f"{kind}:{model}"

    def _outside_path(self, raw_path: str) -> Path | None:
        """The absolute target of an `fs` call pointing outside the project when the open profile allows it."""
        if self._role is not None or not self.config.exec_policy.fs_outside_root or not raw_path:
            return None
        root = self.paths.root.resolve()
        candidate = Path(raw_path).expanduser()
        candidate = (candidate if candidate.is_absolute() else root / candidate).resolve()
        if candidate == root or root in candidate.parents:
            return None
        return candidate

    def _run_fs_outside(self, action: str, target: Path, args: dict[str, Any]) -> tuple[str, str, bool]:
        """`read`, `write` and `edit` outside the project (open profile); never reads secrets or repo metadata."""
        raw = str(args.get("path") or "")
        if (
            (not self.config.privacy.allow_sensitive_files and (is_sensitive_path(str(target)) or is_sensitive_path(raw)))
            or {".git", ".spider"} & set(target.parts)
        ):
            return f"[SENSITIVE_FILE] {target} is a secret file or repository metadata: not read, not written.", "failed", False
        if target.exists() and not target.is_file():
            return f"Error fs.{action}: {target} is not a regular file.", "failed", False
        if action in {"read", "edit"} and target.is_file() and target.stat().st_size > 2_000_000:
            return f"Error fs.{action}: {target} is larger than 2 MB; use `exec` to look at a part of it.", "failed", False
        try:
            if action == "read":
                if not target.is_file():
                    return f"Error fs.read: no such file: {target}", "failed", False
                text = target.read_text(encoding="utf-8", errors="replace")
                bounded, _ = truncate_to_budget(
                    text, max_tokens=self.config.budgets.tool_output_tokens, runs_dir=self.paths.runs_dir, label="fs-outside"
                )
                return f"[OUTSIDE_PROJECT {target}]\n{bounded}", "succeeded", False
            if action == "write":
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(args.get("content") or ""), encoding="utf-8")
                return f"[OUTSIDE_PROJECT] Wrote {target} (not tracked by the timeline: a rewind will not restore it).", "succeeded", False
            if action == "edit":
                old = str(args.get("target") or "")
                text = target.read_text(encoding="utf-8")
                if not old or text.count(old) != 1:
                    return (
                        f"Error fs.edit: `target` must match exactly once in {target} "
                        f"(found {text.count(old) if old else 0}).",
                        "failed",
                        False,
                    )
                target.write_text(text.replace(old, str(args.get("replacement") or "")), encoding="utf-8")
                return f"[OUTSIDE_PROJECT] Edited {target} (not tracked by the timeline).", "succeeded", False
        except (OSError, UnicodeDecodeError) as exc:
            return f"Error fs.{action} on {target}: {exc}", "failed", False
        return (
            f"Error fs.{action}: outside the project only `read`, `write` and `edit` are available; "
            "use `exec` for anything else.",
            "failed",
            False,
        )

    def _resolve_workspace_path(self, rel_path: str) -> Path:
        if not rel_path or rel_path.startswith("/"):
            raise ValueError(f"Relative path required: {rel_path!r}")
        root = self.paths.root.resolve()
        candidate = (root / rel_path).resolve()
        if candidate != root and root not in candidate.parents:
            raise ValueError(f"Access outside workspace is forbidden: {rel_path!r}")
        return candidate

    def _workspace_relative(self, raw: Any) -> Any:
        """Convert an absolute path inside the workspace (symlinks followed) into a relative POSIX path."""
        if not isinstance(raw, str) or not raw.startswith("/"):
            return raw
        root = self.paths.root.resolve()
        try:
            candidate = Path(raw).resolve()
        except OSError:
            return raw
        if candidate == root:
            return "."
        if root in candidate.parents:
            return candidate.relative_to(root).as_posix()
        return raw

    def _record_syntax_error(
        self,
        rel_path: str,
        syntax_err: str,
        active_themes: list[str],
    ) -> None:
        theme_slug = active_themes[0] if active_themes else "general"
        self.theme_memory.record_open_error(
            paths=self.paths,
            db=self.db,
            theme_slug=theme_slug,
            signature=syntax_err,
            context_detail=f"Rejected invalid edit on `{rel_path}`: {syntax_err}",
            title=f"Syntax error in {Path(rel_path).name}",
        )

    def _blocked_sensitive(self, action: str, rel: str) -> str | None:
        if rel and is_sensitive_path(rel) and not self.config.privacy.allow_sensitive_files:
            return (
                f"[BLOCKED_SENSITIVE] `{rel}` looks like a secrets file: fs.{action} is refused "
                "(`[privacy].allow_sensitive_files = false`). Ask the user to handle it."
            )
        return None

    def _touch(self, target: Path, files_touched: list[str]) -> str:
        norm = target.relative_to(self.paths.root.resolve()).as_posix()
        if norm not in files_touched:
            files_touched.append(norm)
        return norm

    def _run_fs(
        self,
        args: dict[str, Any],
        files_touched: list[str],
        active_themes: list[str],
        timeline: TimelineManager | None = None,
        step: int = 0,
        msg_index: int = 2,
    ) -> tuple[str, str, bool]:
        action = str(args.get("action") or "").strip().lower()
        rel = str(self._workspace_relative(args.get("path") or "")).strip()
        outside = self._outside_path(rel)
        if outside is not None:
            return self._run_fs_outside(action, outside, args)

        if self._role is not None:
            # Compare the file the path really leads to (links followed), not the way it was spelled.
            real_rel = rel
            if rel and action not in {"read", "search"}:
                real_rel = self._resolve_workspace_path(rel).relative_to(self.paths.root.resolve()).as_posix()
            role_denied = self._role.deny_fs(action, real_rel)
            if role_denied is not None:
                return role_denied, "failed", False

        if action == "rollback":
            if timeline is None:
                return "Error fs.rollback: timeline unavailable.", "failed", False
            restored = timeline.rollback_files(self.paths.root, to_verified=True)
            if not restored:
                return "No file snapshots available to rollback.", "succeeded", False
            return f"Rolled back files: {', '.join(restored)}.", "succeeded", True

        if action in {"read", "write", "edit", "replace_lines"}:
            blocked = self._blocked_sensitive(action, rel)
            if blocked is not None:
                return blocked, "failed", False

        if action == "read":
            target = self._resolve_workspace_path(rel)
            if not target.exists() or not target.is_file():
                return f"Error fs.read: file not found `{rel}`.", "failed", False
            media_type = _IMAGE_TYPES.get(target.suffix.lower())
            if media_type and self.config.budgets.read_images:
                size = target.stat().st_size
                if size > _IMAGE_MAX_BYTES:
                    return f"[{rel}: picture of {size} bytes, over the {_IMAGE_MAX_BYTES} byte limit: not attached]", "succeeded", False
                import base64  # noqa: PLC0415

                self._pending_images.append(
                    {"media_type": media_type, "data": base64.b64encode(target.read_bytes()).decode("ascii")}
                )
                return (
                    f"[{rel}: picture, {size} bytes, attached to this result for models that read images. "
                    "If you cannot see it, inspect it with a command instead.]"
                ), "succeeded", False
            start = max(1, int(args.get("start_line") or 1))
            requested_end = int(args.get("end_line") or 0)
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
            total = len(lines)
            if start > total:
                return f"[{rel}: {total} lines; start_line {start} is out of bounds]", "succeeded", False
            page_size = 80 if (requested_end <= 0 and total > 120) else 120
            end = min(total, requested_end if requested_end >= start else start + page_size - 1)
            # Whole lines, in order, until the budget is used: never a head + tail with a hole in between.
            budget_chars = max(400, (self.config.budgets.tool_output_tokens - 40) * 4)
            shown: list[str] = []
            used = 0
            for number in range(start, end + 1):
                row = f"{number}: {lines[number - 1]}"
                if len(row) > budget_chars:
                    row = row[:budget_chars] + " [line cut]"
                if shown and used + len(row) + 1 > budget_chars:
                    break
                shown.append(row)
                used += len(row) + 1
            last = start + len(shown) - 1
            if last < end:
                footer = f"\n[stopped at line {last} to fit the output budget; continue with start_line={last + 1}]"
            elif last < total:
                footer = f"\n[{total - last} more line(s) after line {last}; continue with start_line={last + 1}]"
            else:
                footer = ""
            if start == 1 and requested_end <= 0 and total > 120:
                skel = _extract_file_skeleton(self.paths.root, rel)
                if skel:
                    footer += f"\n[SYMBOLS] {skel}"
            body = scrub_secrets("\n".join(shown), extra_env_vars=tuple(self.config.configured_secret_env_vars()))
            return f"[{rel} lines {start}-{last}/{total}]\n{body}{footer}", "succeeded", False

        if action == "write":
            target = self._resolve_workspace_path(rel)
            if target.exists() and target.is_dir():
                return f"Error fs.write: `{rel}` is a directory.", "failed", False
            raw_content = args.get("content")
            if raw_content is None:
                raw_content = args.get("replacement")  # tolerated alias
            if raw_content is None:
                return "Error fs.write: `content` is required; nothing was written.", "failed", False
            content = str(raw_content)
            newline = "\n"
            if target.is_file():
                if content == "" and target.stat().st_size > 0 and not args.get("allow_empty"):
                    return (
                        f"Error fs.write: refusing to empty the existing file `{rel}`. "
                        "Pass `allow_empty=true` if that is really intended.",
                        "failed",
                        False,
                    )
                try:
                    _, newline = _load_text(target)
                except ValueError:
                    newline = "\n"  # replacing a non-UTF-8 file with new text is allowed
            syntax_err = _check_syntax(target, content)
            if syntax_err is not None:
                self._record_syntax_error(rel, syntax_err, active_themes)
                return (
                    f"Error fs.write: {syntax_err}. Write rejected so `{rel}` remains valid.",
                    "failed",
                    False,
                )
            if timeline is not None:
                timeline.capture_before_edit(self.paths.root, rel, step=step, msg_index=msg_index)
            _atomic_write_text(target, content, newline)
            norm = self._touch(target, files_touched)
            return f"File written: `{norm}` ({len(content.splitlines())} lines).", "succeeded", True

        if action == "edit" and not str(args.get("target") or "") and args.get("start_line") is not None:
            # Line numbers instead of a target text: that is `replace_lines`. (Without either, `edit`
            # is still refused below: it must never guess what to overwrite.)
            action = "replace_lines"

        if action == "edit":
            target = self._resolve_workspace_path(rel)
            if not target.exists() or not target.is_file():
                return f"Error fs.edit: file not found `{rel}`.", "failed", False
            try:
                original, newline = _load_text(target)
            except ValueError as exc:
                return f"Error fs.edit: {exc}.", "failed", False
            orig_lines = original.splitlines()
            short_hint = ""
            if len(orig_lines) <= 50:
                short_hint = " Current lines:\n" + "\n".join(
                    f"{i}: {ln}" for i, ln in enumerate(orig_lines, start=1)
                )

            def _apply_patch(
                buf: str,
                p_needle: str,
                p_repl: str,
                *,
                replace_all: bool = False,
                occurrence: Any = None,
            ) -> tuple[str | None, str | None]:
                if not p_needle:
                    return None, f"Error fs.edit: `target` is required (use `write` to replace a whole file).{short_hint}"
                cnt = buf.count(p_needle)
                if cnt > 1 and not replace_all and occurrence is None:
                    where = ", ".join(str(n) for n in _match_lines(buf, p_needle))
                    return None, (
                        f"Error fs.edit: `target` matches {cnt} places in `{rel}` (lines {where}). "
                        "Add surrounding lines to make it unique, or pass `occurrence=N` or `replace_all=true`."
                    )
                if cnt >= 1:
                    if replace_all:
                        return buf.replace(p_needle, p_repl), None
                    if occurrence is not None:
                        wanted = int(occurrence)
                        if not 1 <= wanted <= cnt:
                            return None, f"Error fs.edit: `occurrence` {wanted} is out of range (1-{cnt})."
                        pos = -1
                        for _ in range(wanted):
                            pos = buf.find(p_needle, pos + 1)
                        return buf[:pos] + p_repl + buf[pos + len(p_needle) :], None
                    return buf.replace(p_needle, p_repl, 1), None
                fuzzy = _fuzzy_replace_unique(buf, p_needle, p_repl)
                if fuzzy is None:
                    stale = (
                        " You already modified this file during this turn, so the text you target may be gone:"
                        " read the file again."
                        if norm_rel(rel) in files_touched
                        else ""
                    )
                    return None, f"Error fs.edit: target block not found in `{rel}`.{stale}{short_hint}"
                return fuzzy, None

            raw_edits = args.get("edits")
            patch_count = 0
            if isinstance(raw_edits, list) and raw_edits:
                updated = original
                for idx, item in enumerate(raw_edits, start=1):
                    if not isinstance(item, dict):
                        return f"Error fs.edit: patch #{idx} in `edits` must be an object.", "failed", False
                    p_needle = str(item.get("target") or "")
                    p_repl = item.get("replacement")
                    if p_repl is None:
                        p_repl = item.get("content")
                    if p_repl is None:
                        return f"Error fs.edit: patch #{idx} missing `replacement`.{short_hint}", "failed", False
                    next_buf, err_msg = _apply_patch(updated, p_needle, str(p_repl))
                    if err_msg is not None or next_buf is None:
                        return (
                            f"Error fs.edit: (atomic multi-edit aborted at patch #{idx}) "
                            f"{err_msg.removeprefix('Error fs.edit: ') if err_msg else ''}",
                            "failed",
                            False,
                        )
                    updated = next_buf
                patch_count = len(raw_edits)
            else:
                needle = str(args.get("target") or "")
                raw_replacement = args.get("replacement")
                if raw_replacement is None:
                    raw_replacement = args.get("content")  # tolerated alias
                if raw_replacement is None:
                    return f"Error fs.edit: `replacement` is required.{short_hint}", "failed", False
                next_buf, err_msg = _apply_patch(
                    original,
                    needle,
                    str(raw_replacement),
                    replace_all=bool(args.get("replace_all")),
                    occurrence=args.get("occurrence"),
                )
                if err_msg is not None or next_buf is None:
                    return str(err_msg), "failed", False
                updated = next_buf

            syntax_err = _check_syntax(target, updated)
            if syntax_err is not None:
                self._record_syntax_error(rel, syntax_err, active_themes)
                return (
                    f"Error fs.edit: {syntax_err}. Edit rejected so `{rel}` remains valid.",
                    "failed",
                    False,
                )
            if timeline is not None:
                timeline.capture_before_edit(self.paths.root, rel, step=step, msg_index=msg_index)
            _atomic_write_text(target, updated, newline)
            norm = self._touch(target, files_touched)
            excerpt = _changed_excerpt(original, updated)
            label = f"File edited ({patch_count} patches): `{norm}`." if patch_count else f"File edited: `{norm}`."
            return label + (f" {excerpt}" if excerpt else ""), "succeeded", True

        if action == "replace_lines":
            target = self._resolve_workspace_path(rel)
            if not target.exists() or not target.is_file():
                return f"Error fs.replace_lines: file not found `{rel}`.", "failed", False
            if args.get("start_line") is None:
                return (
                    "Error fs.replace_lines: `start_line` is required (`end_line` defaults to the same line).",
                    "failed",
                    False,
                )
            repl_arg = args.get("replacement")
            if repl_arg is None:
                repl_arg = args.get("content")  # tolerated alias
            if repl_arg is None:
                return "Error fs.replace_lines: `replacement` is required.", "failed", False
            start = max(1, int(args["start_line"]))
            # One line number means one line: `end_line` defaults to `start_line`.
            end = max(start, int(args["end_line"])) if args.get("end_line") is not None else start
            try:
                raw_text, newline = _load_text(target)
            except ValueError as exc:
                return f"Error fs.replace_lines: {exc}.", "failed", False
            lines = raw_text.splitlines()
            if start > len(lines):
                return (
                    f"Error fs.replace_lines: `start_line` {start} exceeds file length ({len(lines)}).",
                    "failed",
                    False,
                )
            repl_str = str(repl_arg)
            repl_lines = repl_str.splitlines() if repl_str else [""]
            repl_lines = _strip_copied_line_numbers(repl_lines, lines)
            new_lines = lines[: start - 1] + repl_lines + lines[end:]
            updated = "\n".join(new_lines) + ("\n" if raw_text.endswith("\n") or not raw_text else "")
            syntax_err = _check_syntax(target, updated)
            if syntax_err is not None:
                self._record_syntax_error(rel, syntax_err, active_themes)
                return (
                    f"Error fs.replace_lines: {syntax_err}. Edit rejected so `{rel}` remains valid.",
                    "failed",
                    False,
                )
            if timeline is not None:
                timeline.capture_before_edit(self.paths.root, rel, step=step, msg_index=msg_index)
            _atomic_write_text(target, updated, newline)
            norm = self._touch(target, files_touched)
            excerpt = _changed_excerpt(raw_text, updated)
            return (
                f"Lines {start}-{end} replaced in `{norm}`." + (f" {excerpt}" if excerpt else ""),
                "succeeded",
                True,
            )

        if action == "search":
            pattern = str(args.get("pattern") or "")
            if not pattern:
                return "Error fs.search: `pattern` is required.", "failed", False
            # Plain text is searched as plain text, in-process. So is a pattern that is not a valid
            # regular expression (`def f(`): refusing it only cost the model another call.
            literal = not any(ch in _REGEX_META for ch in pattern)
            search_note = ""
            if not literal:
                try:
                    re.compile(pattern)
                except re.error:
                    literal = True
                    search_note = "(not a valid regular expression: searched as plain text)\n"

            root_res = self.paths.root.resolve()
            base = self._resolve_workspace_path(rel) if rel else root_res
            matches: list[str] = []
            candidates: list[tuple[str, str]] = []
            ignore_dirs = set(self.config.ignore_dirs)
            allow_sensitive = self.config.privacy.allow_sensitive_files
            files_to_scan = [base] if base.is_file() else sorted(base.rglob("*"))
            for fp in files_to_scan:
                if not fp.is_file():
                    continue
                rel_fp = fp.relative_to(root_res)
                if any(part in ignore_dirs or part.startswith(".spider") for part in rel_fp.parts):
                    continue
                if fp.suffix.lower() in self.config.ignore_exts:
                    continue
                if not allow_sensitive and is_sensitive_path(rel_fp.as_posix()):
                    continue
                try:
                    if fp.stat().st_size > 2_000_000:
                        continue
                    if not literal:
                        candidates.append((str(fp), rel_fp.as_posix()))
                        continue
                    for idx, ln in enumerate(
                        fp.read_text(encoding="utf-8", errors="replace").splitlines(), start=1
                    ):
                        if pattern in ln:
                            matches.append(f"{rel_fp.as_posix()}:{idx}: {ln.strip()[:140]}")
                            if len(matches) >= 35:
                                break
                except OSError:
                    continue
                if len(matches) >= 35:
                    break
            if not literal:
                limit_s = max(1, int(self.config.budgets.search_timeout_seconds))
                try:
                    done = subprocess.run(
                        [sys.executable, "-I", "-c", _SEARCH_WORKER],
                        input=json.dumps({"pattern": pattern, "files": candidates, "limit": 35}),
                        capture_output=True,
                        text=True,
                        timeout=limit_s,
                    )
                    matches = [str(m) for m in json.loads(done.stdout or "[]")]
                except subprocess.TimeoutExpired:
                    return (
                        f"Error fs.search: the pattern ran for more than {limit_s}s and was stopped "
                        "(nested repetitions?). Use a simpler pattern or plain text.",
                        "failed",
                        False,
                    )
                except (OSError, ValueError) as exc:
                    return f"Error fs.search: {exc}.", "failed", False
            if matches:
                secret_vars = tuple(self.config.configured_secret_env_vars())
                return (
                    search_note + scrub_secrets("\n".join(matches), extra_env_vars=secret_vars),
                    "succeeded",
                    False,
                )
            if base.is_file():
                b_lines = base.read_text(encoding="utf-8", errors="replace").splitlines()
                if len(b_lines) <= 50:
                    numbered = "\n".join(f"{i}: {ln}" for i, ln in enumerate(b_lines, start=1))
                    return (
                        f"No matches for `{pattern}` in `{rel}`. File lines:\n{numbered}",
                        "succeeded",
                        False,
                    )
            return f"No matches for `{pattern}`.", "succeeded", False

        return f"Unknown `fs` action: {action!r}", "failed", False

    def _counts_as_verification(self, cmd: str, declared: bool) -> bool:
        """A successful command verifies an edit only if it is a declared verify command or a known
        test/lint/build runner. `echo ok` proves nothing, whoever declares it."""
        return self._is_check_command(cmd, declared) and not _exit_code_masked(cmd)

    def _is_check_command(self, cmd: str, declared: bool) -> bool:
        """The command is a declared check or a known test/lint/build runner (whatever its exit status means)."""
        if _is_trivial_command(cmd):
            return False
        if declared:
            return True
        # `cd pkg && pytest`: the runner is not the first word, and `&&` still lets its failure through.
        for segment in _and_segments(cmd) or [cmd]:
            for pattern in self.config.verify.patterns:
                try:
                    if re.search(pattern, segment):
                        return True
                except re.error:
                    continue
        return False

    def _known_verify_command(self, plan: dict[str, Any] | None, files_touched: list[str]) -> str:
        """The command the model is expected to run before concluding, or '' when none is known."""
        declared = str((plan or {}).get("verify_command") or "").strip()
        if declared and not _is_trivial_command(declared):
            return declared
        return suggest_verify_command(self.db, self.paths.root, files_touched) or ""

    def _harness_check(
        self,
        cmd: str,
        timeout: Any,
        active_themes: list[str],
        open_errors: list[dict[str, Any]],
        learned_errors: list[str],
        files_touched: list[str],
        trace_events: list[dict[str, Any]],
        token_acc: list[int],
        timeline: TimelineManager | None,
        step: int,
    ) -> tuple[str, str]:
        """Run a check on the harness's own initiative, through the same guards as any command.

        Returns `(output, "passed" | "failed" | "not_run")`.
        """
        try:
            out, status = self._run_exec(
                {"command": cmd, "timeout": timeout},
                active_themes=active_themes,
                open_errors=open_errors,
                learned_errors=learned_errors,
                files_touched=files_touched,
                trace_events=trace_events,
                token_acc=token_acc,
                timeline=timeline,
                step=step,
            )
        except Exception as exc:  # noqa: BLE001 - a check that cannot start must not end the turn
            return f"could not run: {exc}", "not_run"
        if status == "succeeded":
            return out, "passed"
        if _was_refused(out) or not out.startswith("exit_code="):
            return out, "not_run"
        return out, "failed"

    def _rewritten_tests(
        self,
        timeline: TimelineManager,
        tests_before: dict[str, str],
        tests_before_complete: bool,
    ) -> list[str]:
        """Test files modified, deleted, or created during the turn, whether by `fs` or a shell command."""
        changed = {f for f in timeline.changed_existing_files(self.paths.root) if _is_test_path(f) or is_test_guard_path(f)}
        changed.update(test_files_changed_since(self.paths.root, tests_before, tests_before_complete))
        return sorted(changed)

    def _check_identity(self, cmd: str, plan_vcmd: str = "") -> tuple[str, str, bool, bool]:
        """`(key, the check alone, hidden?, cuttable?)` of a command, for comparing and rerunning checks."""
        plan_key = _check_key(plan_vcmd) if plan_vcmd else ""

        def is_check(segment: str) -> bool:
            if plan_key and _check_key(segment) == plan_key:
                return True
            return self._is_check_command(segment, declared=False)

        segments = _shell_segments(cmd)
        index = max((i for i, (text, _) in enumerate(segments) if is_check(text)), default=-1)
        if index < 0:
            core = (cmd or "").strip()
            return _check_key(core), core, bool(_exit_code_masked(core)), False
        core, hidden = _check_core(cmd, is_check)
        # Only rerun a hidden check when prior setup operators are all `&&` (e.g. `cd app && pytest | tail`)
        # and the command has no shell substitutions/heredocs (`_NOT_CUTTABLE_RE`).
        safe_prefix = all(op == "&&" for _, op in segments[:index])
        cuttable = safe_prefix and not _NOT_CUTTABLE_RE.search(cmd or "")
        return _check_key(core), core, hidden, cuttable

    def _hidden_by_sandbox(self, cmd: str, output: str) -> str:
        """Explain a `command not found` that is only true inside the sandbox (the home is hidden)."""
        names: list[str] = [m.group(1) for m in _NOT_FOUND_RE.finditer(output)]
        if not names:
            try:
                names = [tok for tok in shlex.split(cmd)[:1] if "=" not in tok]
            except ValueError:
                names = []
        home = str(Path.home())
        for name in names:
            found = shutil.which(name)
            if found and (found == home or found.startswith(home + os.sep)):
                real = os.path.realpath(found)
                if real != found and real.startswith(home + os.sep):
                    # A link in a visible folder (`~/.local/bin`) to a file in a hidden one: naming the
                    # link's folder would send the user to a setting that is already there.
                    return (
                        f"[SANDBOX] `{name}` at `{found}` is a link to `{real}`, and the sandbox hides the home "
                        f"directory. To make it visible, add `{os.path.dirname(real)}` (where the file really is) "
                        f"to `[exec].sandbox_ro_paths` in `.spider/config.toml`."
                    )
                return (
                    f"[SANDBOX] `{name}` is installed at `{found}`, but the sandbox hides the home directory. "
                    f"To make it visible, add `{os.path.dirname(found)}` to `[exec].sandbox_ro_paths` in "
                    f"`.spider/config.toml`."
                )
        return ""

    def _shell(self) -> str:
        """Use bash when available and `[exec].shell == 'auto'`, else POSIX sh."""
        if (self.config.exec_policy.shell or "auto") == "auto" and os.access("/bin/bash", os.X_OK):
            return "/bin/bash"
        return "/bin/sh"

    def _environment_card(self) -> str:
        """Compact 3-line summary of installed CLI tools in the command environment (0 LLM calls)."""
        if self._env_card is not None:
            return self._env_card
        if not self.config.budgets.environment_card:
            self._env_card = ""
            return ""
        probe = "for t in " + " ".join(_PROBED_TOOLS) + '; do command -v "$t" >/dev/null 2>&1 && echo "+$t" || echo "-$t"; done'
        present: list[str] = []
        absent: list[str] = []
        shell_exe = self._shell()
        try:
            argv, _ = self._sandbox_argv(probe)
            done = subprocess.run(
                argv if argv is not None else [shell_exe, "-c", probe],
                cwd=str(self.paths.root),
                capture_output=True,
                text=True,
                timeout=8,
                env=build_child_env(self.config.exec_policy.env_passthrough),
            )
            for line in done.stdout.split():
                if line.startswith("+"):
                    present.append(line[1:])
                elif line.startswith("-"):
                    absent.append(line[1:])
        except (OSError, subprocess.SubprocessError):
            pass
        lines = [f"### Environment (probed by the harness, as `exec` sees it): shell {Path(shell_exe).name}"]
        if present:
            lines.append("- Installed: " + ", ".join(present) + ".")
        if absent:
            lines.append("- Not installed: " + ", ".join(absent) + ".")
        self._env_card = "\n".join(lines)
        return self._env_card

    def _sandbox_argv(self, cmd: str) -> tuple[list[str] | None, str]:
        """Wrap `cmd` in bubblewrap via shared helper (RO system, hidden home, writable workspace)."""
        role = self._role
        return build_bwrap_argv(
            [self._shell(), "-c", cmd],
            self.paths.root,
            sandbox_ro_paths=self.config.exec_policy.sandbox_ro_paths,
            sandbox_network=self.config.exec_policy.sandbox_network,
            mode=self.config.exec_policy.sandbox,
            # A role session never writes through a shell: the kernel throws its writes away, and the
            # harness's own data (the audit of the sessions is in there) is not even visible.
            workspace=(role.sandbox_workspace or "ro") if role is not None else "rw",
            hide_paths=[self.paths.spider_dir] if role is not None else (),
        )

    def role_readonly_mode(self) -> str:
        """How a role's shell commands are kept from writing here: "overlay", "ro", or "" (then no shell)."""
        return readonly_sandbox_mode(self.config.exec_policy.sandbox)[0]

    def _run_capture(self, cmd: str, timeout: int) -> tuple[int | None, str]:
        """Run a check for the harness itself and return `(exit code, output)`; None on a timeout.

        Used by the Prey team's gate: no memory entry, no learning. It runs in a throwaway overlay when
        one works here (what the tests write is discarded), otherwise like any `exec`.
        """
        mode = self.role_readonly_mode()
        if mode == "overlay":
            sandbox_argv, _note = build_bwrap_argv(
                ["/bin/sh", "-c", cmd],
                self.paths.root,
                sandbox_ro_paths=self.config.exec_policy.sandbox_ro_paths,
                sandbox_network=self.config.exec_policy.sandbox_network,
                mode=self.config.exec_policy.sandbox,
                workspace="overlay",
                hide_paths=[self.paths.spider_dir],
            )
        else:
            sandbox_argv, _note = build_bwrap_argv(
                ["/bin/sh", "-c", cmd],
                self.paths.root,
                sandbox_ro_paths=self.config.exec_policy.sandbox_ro_paths,
                sandbox_network=self.config.exec_policy.sandbox_network,
                mode=self.config.exec_policy.sandbox,
            )
        try:
            proc = subprocess.Popen(
                sandbox_argv if sandbox_argv is not None else cmd,
                shell=sandbox_argv is None,
                cwd=str(self.paths.root),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
                env=build_child_env(self.config.exec_policy.env_passthrough),
            )
        except OSError as exc:
            return None, f"could not start: {exc}"
        pgid = os.getpgid(proc.pid) if hasattr(os, "getpgid") else 0
        try:
            out, _ = proc.communicate(timeout=max(1, int(timeout)))
            code: int | None = int(proc.returncode or 0)
        except subprocess.TimeoutExpired:
            if pgid > 0:
                terminate_process_group(pgid, proc.pid, grace_s=0.2)
            try:
                out, _ = proc.communicate(timeout=0.5)
            except Exception:
                out = ""
            code = None
        finally:
            if pgid > 0:
                terminate_process_group(pgid, proc.pid, grace_s=0.05)
        secret_vars = tuple(self.config.configured_secret_env_vars())
        return code, scrub_secrets((out or "").strip(), extra_env_vars=secret_vars)

    def _exec_needs_confirmation(self, cmd: str) -> bool:
        if not self.config.exec_policy.confirm:
            return False
        if self._counts_as_verification(cmd, declared=False):
            return False  # known test/lint/build runners are approved in advance
        for pattern in self.config.exec_policy.auto_allow:
            try:
                if re.search(pattern, cmd):
                    return False
            except re.error:
                continue
        return True

    _LONG_CMD_RE = re.compile(
        r"(?:^|[;&|]\s*|\s)(?:apt-get|apt|pip3?|uv|npm|pnpm|yarn|cargo|make|cmake|gcc|g\+\+|clang|pytest|docker\s+build|go\s+(?:build|test))\b"
    )

    def _check_exec_policy(self, cmd: str) -> str | None:
        if not self.config.exec_policy.block_destructive:
            return None
        for pattern in self.config.exec_policy.blocked_patterns:
            try:
                if re.search(pattern, cmd, re.IGNORECASE):
                    return (
                        f"[BLOCKED_BY_POLICY] Destructive command blocked by `[exec]` safety policy "
                        f"(matched pattern: `{pattern}`)."
                    )
            except re.error:
                continue
        return None

    def _run_exec(
        self,
        args: dict[str, Any],
        active_themes: list[str],
        open_errors: list[dict[str, Any]],
        learned_errors: list[str],
        files_touched: list[str],
        trace_events: list[dict[str, Any]],
        token_acc: list[int],
        timeline: TimelineManager | None = None,
        step: int = 0,
    ) -> tuple[str, str]:
        cmd = str(args.get("command") or "").strip()
        if not cmd:
            return "Error exec: `command` is empty.", "failed"
        blocked_msg = self._check_exec_policy(cmd)
        if blocked_msg is not None:
            return blocked_msg, "failed"
        if self._role is not None:
            role_denied = self._role.deny_exec(cmd, bool(args.get("background")))
            if role_denied is not None:
                return role_denied, "failed"
        if self._exec_needs_confirmation(cmd):
            if self.confirm_exec is None:
                return (
                    "[CONFIRMATION_REQUIRED] `[exec].confirm = true` and nobody can be asked here: command not run.",
                    "failed",
                )
            if not self.confirm_exec(cmd):
                return "[DENIED_BY_USER] The user refused this command. Do not retry it; propose another way.", "failed"
        raw_timeout = args.get("timeout")
        cfg_default = max(1, min(900, int(getattr(self.config.exec_policy, "default_timeout", 120) or 120)))
        default_timeout = max(180, cfg_default) if self._LONG_CMD_RE.search(cmd) else cfg_default
        timeout = max(1, min(900, int(raw_timeout if raw_timeout is not None else default_timeout)))
        wants_keep = bool(args.get("keep"))
        is_bg = bool(args.get("background")) or wants_keep
        keep = wants_keep and self.config.exec_policy.allow_kept_processes and self._role is None
        secret_vars = tuple(self.config.configured_secret_env_vars())
        child_env = build_child_env(self.config.exec_policy.env_passthrough)
        sandbox_argv, sandbox_note = self._sandbox_argv(cmd)
        if self._role is not None and sandbox_argv is None:
            return "[ROLE_DENIED] No sandbox could be built for this command: a role session does not run it.", "failed"
        popen_cmd: list[str] | str = sandbox_argv if sandbox_argv is not None else [self._shell(), "-c", cmd]
        use_shell = False
        if sandbox_note and self._warned_unsandboxed:
            sandbox_note = ""  # said once per session
        elif sandbox_note:
            self._warned_unsandboxed = True

        if is_bg:
            if keep and isinstance(popen_cmd, list):
                # The sandbox normally ends with its parent; a kept thread must not.
                popen_cmd = [a for a in popen_cmd if a != "--die-with-parent"]
            self.paths.runs_dir.mkdir(parents=True, exist_ok=True)
            bg_name = f"bg-{int(time.time())}-{os.getpid()}-{step}.log"
            bg_path = self.paths.runs_dir / bg_name
            bg_fh = open(bg_path, "ab")
            try:
                proc = subprocess.Popen(
                    popen_cmd,
                    shell=use_shell,
                    cwd=str(self.paths.root),
                    stdout=bg_fh,
                    stderr=subprocess.STDOUT,
                    text=True,
                    start_new_session=True,
                    env=child_env,
                )
            finally:
                bg_fh.close()
            pgid = os.getpgid(proc.pid) if hasattr(os, "getpgid") else 0
            rec_cp = timeline.current_checkpoint_id() if timeline is not None else 0
            if timeline is not None:
                timeline.register_process(
                    proc.pid, pgid, cmd, step=step, background=True, popen_handle=proc, keep=keep
                )
            time.sleep(0.1)
            rc = proc.poll()
            if rc is not None:
                if timeline is not None:
                    timeline.mark_process_exited(proc.pid, reason="exited")
                status = "succeeded" if rc == 0 else "failed"
                return (
                    f"[BACKGROUND_EXITED pid={proc.pid} exit_code={rc} log=.spider/runs/{bg_name}] "
                    f"Command finished immediately (inspect with `spider read-run {bg_name}`)."
                ), status
            if keep:
                return (
                    f"[BACKGROUND_KEPT pid={proc.pid} pgid={pgid} checkpoint=#{rec_cp} log=.spider/runs/{bg_name}] "
                    f"Left running after this turn; cut only if this branch is rewound. "
                    f"Stop it with `kill {proc.pid}` once it is no longer needed.",
                    "succeeded",
                )
            refused = (
                "[KEEP_REFUSED] `[exec] allow_kept_processes = false`: the process will end with the turn. "
                if wants_keep
                else ""
            )
            return (
                f"{refused}[BACKGROUND_STARTED pid={proc.pid} pgid={pgid} checkpoint=#{rec_cp} log=.spider/runs/{bg_name}] "
                f"Tracked for RAM cleanup on rewind, rollback, or turn end (read log via `spider read-run {bg_name}`).",
                "succeeded",
            )

        proc = subprocess.Popen(
            popen_cmd,
            shell=use_shell,
            cwd=str(self.paths.root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
            env=child_env,
        )
        pgid = os.getpgid(proc.pid) if hasattr(os, "getpgid") else 0
        if timeline is not None:
            timeline.register_process(
                proc.pid, pgid, cmd, step=step, background=False, popen_handle=proc
            )
        try:
            out_s, err_s = proc.communicate(timeout=timeout)
            combined = (out_s or "") + ("\n" + err_s if err_s else "")
            exit_code = int(proc.returncode or 0)
            if sandbox_argv is not None:
                left_behind = bool(_BACKGROUND_JOB_RE.search(cmd))
            else:
                left_behind = _group_has_members(pgid)
                if left_behind:
                    time.sleep(0.03)
                    left_behind = _group_has_members(pgid)
            if pgid > 0:
                terminate_process_group(pgid, proc.pid, grace_s=0.05)
            if left_behind:
                combined = f"{combined}\n{_THREADS_CUT_NOTE}"
            if timeline is not None:
                timeline.mark_process_exited(proc.pid, reason="exited")
        except subprocess.TimeoutExpired:
            if pgid > 0:
                terminate_process_group(pgid, proc.pid, grace_s=0.2)
            try:
                out_s, err_s = proc.communicate(timeout=0.2)
            except Exception:
                out_s, err_s = "", ""
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
            if timeline is not None:
                timeline.mark_process_exited(proc.pid, reason="timeout")
                if proc.pid not in timeline.reaped_pids:
                    timeline.reaped_pids.append(proc.pid)
            partial = ((out_s or "") + ("\n" + err_s if err_s else "")).strip()
            combined = (
                f"Timeout after {timeout}s (process group terminated) for command: {cmd}\n"
                "Pass a longer `timeout` in `exec` if this command legitimately needs more time."
            )
            if partial:
                combined += f"\n{partial}"
            exit_code = 124

        clean = scrub_secrets(combined.strip(), extra_env_vars=secret_vars)
        if sandbox_note:
            clean = f"{sandbox_note}\n{clean}".strip()
        if exit_code == 127 and sandbox_argv is not None:
            hidden = self._hidden_by_sandbox(cmd, clean)
            if hidden:
                clean = f"{clean}\n{hidden}".strip()
        bounded, _ = truncate_to_budget(
            clean or "(no output)",
            max_tokens=self.config.budgets.tool_output_tokens,
            runs_dir=self.paths.runs_dir,
            label="exec",
            extra_env_vars=secret_vars,
        )

        if self._role is not None:
            # A role session of a Prey team: a branch that may be thrown away must teach the memory nothing.
            return f"exit_code={exit_code}\n{bounded}", ("succeeded" if exit_code == 0 else "failed")

        if exit_code != 0:
            known = self.theme_memory.lookup_known_error(
                self.db, clean, active_themes=active_themes, limit=2
            )
            sig = extract_error_signature(clean) or f"exit_code={exit_code} on `{cmd}`"
            theme_slug = active_themes[0] if active_themes else "general"
            recorded = self.theme_memory.record_open_error(
                paths=self.paths,
                db=self.db,
                theme_slug=theme_slug,
                signature=sig,
                context_detail=f"Command `{cmd}` failed (exit_code={exit_code}).",
            )
            open_errors.append(
                {"command": cmd, "output": clean, "exit_code": exit_code, "code": recorded.code, "theme": theme_slug}
            )
            hint_lines: list[str] = []
            if known:
                hint_lines.append("\n[Thematic Memory — Known error detected (0 tokens)]")
                for k in known:
                    detail = (
                        f"Cause: {k['cause']}"
                        if k["status"] == "open"
                        else f"Cause: {k['cause']} | Fix: {k['fix']}"
                    )
                    hint_lines.append(
                        f"- `{k['code']}` (theme `{k['theme_slug']}`, occ={k['occurrences']}): {detail}"
                    )
            return f"exit_code={exit_code}\n{bounded}" + "\n".join(hint_lines), "failed"

        # Only the command that failed can show that its failure is fixed: an unrelated success
        # (`echo`, `ls`, another test) resolves nothing and teaches nothing.
        resolved = [e for e in open_errors if _cmd_key(str(e.get("command") or "")) == _cmd_key(cmd)]
        if resolved:
            last_err = resolved[-1]
            res_ctx = (
                f"Command `{cmd}` succeeded after editing files: "
                f"{', '.join(files_touched) or 'none'}."
            )
            err_obj, promoted, l_in, l_out = self.theme_memory.auto_learn_from_resolution(
                paths=self.paths,
                db=self.db,
                provider=(self.provider if self.config.budgets.llm_error_learning else None),
                open_error=last_err,
                resolution_context=res_ctx,
                active_themes=active_themes,
                auto_promote_threshold=self.config.budgets.auto_promote_threshold,
                trust_model_critical=self.config.budgets.trust_model_critical,
            )
            token_acc[0] += l_in
            token_acc[1] += l_out
            if err_obj is not None:
                tag = f"{err_obj.code} (promoted to method)" if promoted else err_obj.code
                learned_errors.append(tag)
                trace_events.append(
                    {
                        "type": "self_improve",
                        "tool": "theme_memory",
                        "output": f"Lesson recorded: {tag} — {err_obj.title}",
                    }
                )
            open_errors[:] = [e for e in open_errors if e not in resolved]

        return f"exit_code=0\n{bounded}", "succeeded"

    def _run_quiet(self, cmd: str, timeout: int) -> int | None:
        """Run a harness-built command like `exec` does (same sandbox, same environment), keeping nothing of it.

        No memory entry, no learning, no trace event: this is the harness looking at the workspace, not a
        step of the model. Returns the exit code, or None on a timeout or when it could not start.
        """
        sandbox_argv, _note = self._sandbox_argv(cmd)
        try:
            proc = subprocess.Popen(
                sandbox_argv if sandbox_argv is not None else cmd,
                shell=sandbox_argv is None,
                cwd=str(self.paths.root),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=build_child_env(self.config.exec_policy.env_passthrough),
            )
        except OSError:
            return None
        pgid = os.getpgid(proc.pid) if hasattr(os, "getpgid") else 0
        try:
            proc.wait(timeout=max(1, int(timeout)))
            return int(proc.returncode or 0)
        except subprocess.TimeoutExpired:
            return None
        finally:
            if pgid > 0:
                terminate_process_group(pgid, proc.pid, grace_s=0.1)

    def _trace_failing_check(self, command: str) -> dict[str, Any] | None:
        """Repeat a failing `python -m unittest ...` check under Prey's line tracer; None when it cannot be done."""
        budget = max(2, int(getattr(self.config.prey, "trace_budget_seconds", 20)))
        runs = self.paths.runs_dir
        try:
            runs.mkdir(parents=True, exist_ok=True)
            script = runs / "prey_tracer.py"
            if not script.is_file() or script.read_text(encoding="utf-8") != TRACER_SOURCE:
                script.write_text(TRACER_SOURCE, encoding="utf-8")
            out_file = runs / f"prey-trace-{os.getpid()}-{int(time.time() * 1000)}.json"
            rel = lambda p: p.relative_to(self.paths.root).as_posix()  # noqa: E731
            trace_cmd = build_trace_command(
                command, rel(script), rel(out_file), budget,
                widen=bool(getattr(self.config.prey, "trace_neighbour_tests", True)),
                root=self.paths.root,
            )
        except (OSError, ValueError):
            return None
        if trace_cmd is None or self._check_exec_policy(trace_cmd):
            return None
        self._run_quiet(trace_cmd, timeout=budget * 3 + 20)
        data = load_trace(out_file)
        try:
            out_file.unlink()
        except OSError:
            pass
        return data or None

    def _active_tools(self, user_request: str = "") -> list[dict[str, Any]]:
        """Return only tools relevant to the active workspace configuration and request."""
        mcp_summary = self.db.list_mcp_summary()
        cached_servers = {str(r.get("server") or "").strip().lower() for r in mcp_summary}
        uncached_cfg = any(k.strip().lower() not in cached_servers for k in self.config.mcp_servers)
        used_mcp_before = self._mcp_session_active
        if not used_mcp_before and mcp_summary:
            used_mcp_before = (
                self.db.conn.execute(
                    "SELECT 1 FROM tool_calls WHERE tool_name = 'mcp' LIMIT 1"
                ).fetchone()
                is not None
            )
        matched_mcp = self.db.search_mcp_tools(user_request, limit=2) if (mcp_summary and user_request) else []
        has_mcp = uncached_cfg or used_mcp_before or (
            bool(mcp_summary)
            and is_mcp_relevant_to_query(
                user_request,
                mcp_summary,
                matched_mcp,
                self.config.mcp_servers.keys(),
            )
        )
        if has_mcp:
            self._mcp_session_active = True
        has_web = bool(self.config.web.enabled)
        out: list[dict[str, Any]] = []
        for t in COMPACT_TOOLS:
            tname = t["function"]["name"]
            if tname == "mcp" and not has_mcp:
                continue
            if tname == "web" and not has_web:
                continue
            out.append(t)
        return out

    def _compact_mid_loop_messages(
        self,
        messages: list[dict[str, Any]],
        files_touched: list[str] | None = None,
        force: bool = False,
    ) -> None:
        """Keep active tool-loop history bounded (byte-identical append-only below threshold for prompt cache)."""
        tool_indices = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
        asst_tc_indices = [
            i for i, m in enumerate(messages) if m.get("role") == "assistant" and m.get("tool_calls")
        ]
        budget = max(0, int(self.config.budgets.history_tool_tokens))
        total_tool_tokens = sum(estimate_tokens(str(messages[i].get("content") or "")) for i in tool_indices)
        total_tool_tokens += sum(
            estimate_tokens(json.dumps(messages[i].get("tool_calls") or [], ensure_ascii=False))
            for i in asst_tc_indices
        )
        skip_tools = (
            getattr(self.config.budgets, "stepped_compaction", True)
            and not force
            and budget > 0
            and total_tool_tokens <= budget
        )
        if not skip_tools:
            touched_set = {norm_rel(p) for p in (files_touched or ()) if p}
            if touched_set and len(tool_indices) > 1:
                for idx in tool_indices[:-1]:
                    content = str(messages[idx].get("content") or "")
                    parsed = parse_tool_envelope(content)
                    if parsed is None:
                        continue
                    call_uuid, tool_name, body = parsed
                    if tool_name == "fs" and body.startswith("[") and not body.startswith("[tool summary]"):
                        first_line = body.splitlines()[0]
                        m_read = re.match(r"^\[([^\s\]]+)\s+lines\s+\d+-\d+/\d+\]", first_line)
                        if m_read and norm_rel(m_read.group(1)) in touched_set:
                            short = f"[tool summary] {first_line[:120]} (stale pre-edit read compacted)"
                            messages[idx]["content"] = format_tool_envelope(call_uuid, tool_name, short)
            # Compact in a single batch down to half budget so subsequent steps remain append-only.
            target_keep = (budget // 2) if (getattr(self.config.budgets, "stepped_compaction", True) and budget > 0) else budget
            used = 0
            keep_whole: set[int] = set(tool_indices[-2:])
            for idx in reversed(tool_indices):
                used += estimate_tokens(str(messages[idx].get("content") or ""))
                if used <= target_keep:
                    keep_whole.add(idx)
            if len(tool_indices) > 2:
                for idx in tool_indices[:-2]:
                    if idx in keep_whole:
                        continue
                    content = str(messages[idx].get("content") or "")
                    parsed = parse_tool_envelope(content)
                    if parsed is not None:
                        call_uuid, tool_name, body = parsed
                        if len(body) > 140 and not body.startswith("[tool summary]"):
                            first_line = body.splitlines()[0][:120]
                            short = f"[tool summary] {first_line} (... {len(body)} chars)"
                            messages[idx]["content"] = format_tool_envelope(call_uuid, tool_name, short)
                    elif len(content) > 140 and not content.startswith("[tool summary]"):
                        first_line = content.splitlines()[0][:120]
                        messages[idx]["content"] = f"[tool summary] {first_line} (... {len(content)} chars)"
            if len(asst_tc_indices) > 2:
                for idx in asst_tc_indices[:-2]:
                    compacted_calls: list[dict[str, Any]] = []
                    for tc in messages[idx]["tool_calls"]:
                        args = tc.get("arguments")
                        if isinstance(args, dict):
                            new_args = dict(args)
                            for key in ("content", "replacement", "target"):
                                val = new_args.get(key)
                                if isinstance(val, str) and len(val) > 180 and not val.startswith("<compacted "):
                                    new_args[key] = f"<compacted {len(val)} chars>"
                            edits_val = new_args.get("edits")
                            if isinstance(edits_val, list) and len(json.dumps(edits_val, ensure_ascii=False)) > 240:
                                new_args["edits"] = f"<compacted {len(edits_val)} edits>"
                            compacted_calls.append({**tc, "arguments": new_args})
                        else:
                            compacted_calls.append(tc)
                    messages[idx]["tool_calls"] = compacted_calls
            for m in messages:
                if m.get("role") == "assistant" and "thinking_blocks" in m:
                    m.pop("thinking_blocks", None)

    def _execute_tool(
        self,
        call: LLMToolCall,
        active_themes: list[str],
        open_errors: list[dict[str, Any]],
        learned_errors: list[str],
        files_touched: list[str],
        trace_events: list[dict[str, Any]],
        token_acc: list[int],
        plan_holder: dict[str, Any],
        web_tool: WebTool,
        timeline: TimelineManager | None = None,
        step: int = 0,
        msg_index: int = 2,
    ) -> tuple[str, str, bool, bool]:
        name = call.name.strip().lower()
        args = call.arguments or {}
        try:
            if self._role is not None:
                role_denied = self._role.deny_tool(name)
                if role_denied is not None:
                    return role_denied, "failed", False, False
            if name == "plan":
                raw_steps = args.get("steps")
                steps = (
                    [str(s).strip() for s in raw_steps if str(s).strip()][:6]
                    if isinstance(raw_steps, list)
                    else []
                )
                verify_cmd = str(args.get("verify_command") or "").strip()
                if not steps:
                    return "Error plan: `steps` must be a non-empty list.", "failed", False, False
                raw_reqs = args.get("requirements") if isinstance(args.get("requirements"), list) else []
                plan_holder["active"] = {
                    "steps": steps,
                    "verify_command": verify_cmd,
                    "requirements": raw_reqs,
                }
                plan_note = (
                    " [PLAN_NOTE] That verify command checks nothing: it will not count as a verification."
                    if verify_cmd and _is_trivial_command(verify_cmd)
                    else ""
                )
                return (
                    f"[PLAN_OK] Steps accepted (verify: `{verify_cmd or 'none'}`). Execute step 1 now.{plan_note}",
                    "succeeded",
                    False,
                    False,
                )

            if name == "ctx":
                pack = self.packer.build_context_pack(
                    self.db,
                    query=str(args.get("query") or ""),
                    focus_files=[str(args["file"])] if args.get("file") else None,
                    budget_tokens=int(args.get("budget") or 1200),
                    project_root=self.paths.root,
                    skills_config=self.config.skills,
                    requested_skill=(str(args["skill"]) if args.get("skill") else None),
                )
                for th in pack.active_themes:
                    if th not in active_themes:
                        active_themes.append(th)
                return pack.text, "succeeded", False, False

            if name == "fs":
                fs_act = str(args.get("action") or "").strip().lower()
                if fs_act in {"verify", "verify_command", "test"}:
                    vcmd = str(args.get("verify_command") or args.get("command") or "").strip()
                    if vcmd:
                        v_out, v_status = self._run_exec(
                            {"command": vcmd},
                            active_themes=active_themes,
                            open_errors=open_errors,
                            learned_errors=learned_errors,
                            files_touched=files_touched,
                            trace_events=trace_events,
                            token_acc=token_acc,
                            timeline=timeline,
                            step=step,
                        )
                        plan_vcmd = str((plan_holder["active"] or {}).get("verify_command") or "")
                        is_ver = v_status == "succeeded" and self._counts_as_verification(
                            vcmd,
                            declared=bool(plan_vcmd) and _cmd_key(vcmd) == _cmd_key(plan_vcmd),
                        )
                        if v_status == "succeeded" and not is_ver:
                            v_out += "\n[NOT_A_VERIFICATION] That command checks nothing; run a real test before concluding."
                        return v_out, v_status, False, is_ver
                    return (
                        "Error fs: use `exec(command=...)` to run tests, or pass `verify_command` to `fs.edit`.",
                        "failed",
                        False,
                        False,
                    )
                out, status, mutated = self._run_fs(
                    args,
                    files_touched,
                    active_themes,
                    timeline=timeline,
                    step=step,
                    msg_index=msg_index,
                )
                auto_verified = False
                vcmd = str(args.get("verify_command") or "").strip()
                if mutated and vcmd:
                    v_out, v_status = self._run_exec(
                        {"command": vcmd},
                        active_themes=active_themes,
                        open_errors=open_errors,
                        learned_errors=learned_errors,
                        files_touched=files_touched,
                        trace_events=trace_events,
                        token_acc=token_acc,
                        timeline=timeline,
                        step=step,
                    )
                    if v_status == "succeeded":
                        out = f"{out}\n[AUTO_VERIFY `{vcmd}`]\n{v_out}"
                        auto_verified = self._counts_as_verification(vcmd, declared=True)
                        if not auto_verified:
                            out += "\n[NOT_A_VERIFICATION] That command checks nothing; run a real test before concluding."
                    else:
                        # The edit is on disk and only the check failed. Without saying so, the model
                        # resends the same edit, then targets text that its own edit already replaced.
                        out = (
                            f"{out}\n[EDIT_APPLIED_CHECK_FAILED] The edit above IS on disk, and `{vcmd}` still "
                            "fails (output below). Do not send the same edit again: read the failure, then "
                            "change something else (another line or another file), or undo with `fs` "
                            "`rollback`.\n"
                            f"[AUTO_VERIFY `{vcmd}`]\n{v_out}"
                        )
                        status = "failed"
                elif mutated and not vcmd:
                    suggested = suggest_verify_command(self.db, self.paths.root, files_touched)
                    if suggested:
                        out = f"{out} (Suggested verify: `{suggested}`)"
                return out, status, mutated, auto_verified

            if name == "exec":
                watch = (
                    self._role is None
                    and bool(self.config.exec_policy.watch_workspace)
                    and not args.get("background")
                    and not args.get("keep")
                )
                before = _web_state(self.paths.root) if watch else {}
                out, status = self._run_exec(
                    args,
                    active_themes=active_themes,
                    open_errors=open_errors,
                    learned_errors=learned_errors,
                    files_touched=files_touched,
                    trace_events=trace_events,
                    token_acc=token_acc,
                    timeline=timeline,
                    step=step,
                )
                moved = _web_changes(before, _web_state(self.paths.root)) if watch else []
                for rel in moved[:50]:
                    if rel == "*":
                        self._moved_unlisted = True
                        continue
                    norm = norm_rel(rel)
                    if norm not in files_touched:
                        files_touched.append(norm)
                return out, status, bool(moved), False

            if name == "mcp":
                out = self.mcp.execute(
                    action=str(args.get("action") or "list"),
                    target=args.get("target"),
                    query=args.get("query"),
                    arguments=args.get("arguments"),
                )
                return out, "succeeded", False, False

            if name == "web":
                out = web_tool.execute(
                    action=str(args.get("action") or "search"),
                    query=args.get("query"),
                    url=args.get("url"),
                )
                return out, "succeeded", False, False

            return f"Unknown tool: {call.name}", "failed", False, False
        except (ValueError, MCPBridgeError, WebToolError, OSError) as exc:
            return f"Tool error `{call.name}`: {exc}", "failed", False, False

    def run_turn(
        self,
        user_request: str,
        max_steps: int | None = None,
        resume_prey: bool | None = None,
    ) -> TurnResult:
        """Execute one full user <-> AI turn with Plan-Execute-Verify, UUID tracking & inline summary."""
        turn_number = self.db.get_next_turn_number()
        tokens_in = 0
        tokens_out = 0
        trace_events: list[dict[str, Any]] = []
        files_touched: list[str] = []
        open_errors: list[dict[str, Any]] = []
        learned_errors: list[str] = []
        tracker = ToolExecutionTracker()
        redactor = getattr(self.provider, "redactor", None)
        pii_before = int(getattr(redactor, "total_redactions", 0)) if redactor else 0
        plan_holder: dict[str, Any] = {"active": None}
        web_tool = WebTool(self.paths, self.db, self.config)
        web_tool.allow_urls_from_text(user_request)
        active_next_step: str | None = None
        self.theme_memory.begin_turn(turn_number)

        timeline: TimelineManager | None = None
        try:
            self._pending_images.clear()
            if self.auto_sync_before_turn:
                sync_rep = self.indexer.sync(
                    self.paths,
                    self.db,
                    self.config,
                    provider=(self.provider if self.config.budgets.ai_index else None),
                    full=False,
                )
                tokens_in += sync_rep.tokens_in
                tokens_out += sync_rep.tokens_out
                if self.config.skills.enabled:
                    weave_rep = SkillWeaver().weave(
                        self.paths, self.db, self.config.skills, provider=self.provider, full=False
                    )
                    tokens_in += weave_rep.tokens_in
                    tokens_out += weave_rep.tokens_out

            pack = self.packer.build_context_pack(
                self.db,
                query=user_request,
                budget_tokens=self.config.budgets.context_pack_tokens,
                project_root=self.paths.root,
                skills_config=self.config.skills,
            )
            active_themes = list(pack.active_themes)
            memory_block = self.compaction.build_session_memory_block(
                self.paths,
                self.db,
                keep_last=self.config.budgets.keep_recent_summaries,
                last_reply_chars=self.config.budgets.keep_last_reply_chars,
            )

            # Only what can be computed: the cached MCP schemas that are not injected. (The former
            # "+180 tokens per file not selected" was an invented constant, not a measurement.)
            tokens_saved_est = self.mcp.estimate_schema_tokens_saved()

            model_key = self._model_key()
            inner_prov = getattr(self.provider, "inner", self.provider)
            prov_cfg = getattr(inner_prov, "config", None) or self.config.providers.get(
                str(getattr(inner_prov, "name", "") or self.config.default_provider)
            )
            initial_tier = str(getattr(prov_cfg, "initial_tier", "") or "")
            active_tier = self.scaffold.resolve_tier(
                self.db, model_key, self.config.scaffold, initial_tier=initial_tier
            )
            tier_cfg = self.scaffold.tier_settings(active_tier)
            preinjected_complete_files = {
                norm_rel(m.group(1))
                for m in re.finditer(r"#### `([^`]+)` \(COMPLETE FILE,", pack.text)
            }
            eff_resume_prey = self.resume_prey if resume_prey is None else bool(resume_prey)
            mutant_mode = str(getattr(self.config.mutant, "mode", "off") or "off").strip().lower()
            mutant: MutantEngine | None = (
                MutantEngine(self.paths, self.config.mutant, model_key=model_key)
                if mutant_mode in {"learn", "static"}
                else None
            )
            mutant_task_type = ""
            mutant_events: list[str] = []
            collected_mutant_dirs: list[dict[str, str]] = []
            observed_turn_parts: list[str] = [user_request, pack.text] if mutant is not None else []
            if mutant is not None and redactor is not None:
                mutant.hydrate_redactor(redactor)
            if (
                redactor is not None
                and self.config.privacy.learn_from_project_data
                and callable(getattr(redactor, "learn_from_root", None))
            ):
                redactor.learn_from_root(self.paths.root, max_values=self.config.privacy.learn_max_values)

            prey_max_toks_override = (
                int(tier_cfg["prey_envelop_max_tokens"])
                if int(self.config.prey.envelop_max_tokens) == 420
                else None
            )
            prey = PreyEngine(
                self.paths,
                self.db,
                self.config.prey,
                turn_number=turn_number,
                user_request=user_request,
                privacy_config=self.config.privacy,
                secret_env_vars=tuple(self.config.configured_secret_env_vars()),
                resume_previous=eff_resume_prey,
                include_strategy=bool(tier_cfg.get("prey_include_strategy", True)),
                envelop_max_tokens_override=prey_max_toks_override,
            )
            prey_ctx = prey.render_active_context()
            tests_before, tests_before_complete = scan_test_files(self.paths.root)

            active_tools = self._active_tools(user_request)
            user_blocks = [
                memory_block,
                f"## Graph Context ({pack.token_count} tok)\n{pack.text}",
            ]
            env_card = self._environment_card()
            if env_card:
                user_blocks.append(env_card)
            if prey_ctx:
                user_blocks.append(prey_ctx)
            user_blocks.append(f"## Request\n{user_request}")
            if tier_cfg["include_pair_instruction"]:
                user_blocks.append(INLINE_PAIR_INSTRUCTION)
            sys_prompt = str(tier_cfg["system_prompt"])
            if self.config.budgets.persist_rule and str(tier_cfg.get("tier") or "standard") != "minimal":
                sys_prompt = f"{sys_prompt}{_PERSIST_RULE}"
            if (
                redactor is not None
                and self.config.privacy.explain_placeholders
                and not isinstance(self.provider, PIIRedactingProvider)
            ):
                sys_prompt = f"{sys_prompt}\n\n{MODEL_NOTICE}"
            if mutant is not None:
                mutant_task_type, _ = mutant.classify_task(user_request, pack.selected_files)
                if mutant_task_type == "tabular" and redactor is not None:
                    redactor.redact_tabular_columns = True
                mutant_addon = mutant.build_prompt_addon(
                    task_type=mutant_task_type,
                    active_themes=active_themes,
                    pii_active=redactor is not None,
                )
                if mutant_addon:
                    sys_prompt = f"{sys_prompt}\n\n{mutant_addon}"
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": "\n\n".join(user_blocks)},
            ]

            timeline = TimelineManager()
            timeline.mark_initial(msg_index=len(messages))

            if max_steps is not None:
                steps_limit = max_steps
            elif int(self.config.budgets.max_steps) in (12, 20) and (self.config.scaffold.mode or "auto").strip().lower() != "off":
                steps_limit = int(tier_cfg.get("suggested_max_steps", self.config.budgets.max_steps))
            else:
                steps_limit = int(self.config.budgets.max_steps)
            final_reply = ""
            extra_learn_tokens = [0, 0]
            consecutive_duplicates = 0
            consecutive_failures = 0
            last_edit_epoch = -1
            last_verified_epoch = -1
            verify_nudges = 0
            check_nudges = 0
            prey_revisit_nudges = 0
            final_checks_run = 0
            harness_rerun = ""
            harness_rerun_cmd = ""
            unfinished_nudges = 0
            last_unfinished_tool_count = -1
            strict_checks = bool(self.config.verify.strict)
            tests_may_change = _request_allows_test_edit(user_request)
            open_checks: dict[str, str] = {}
            passed_at: dict[str, int] = {}
            self._moved_unlisted = False
            performed_verified_action = False
            failing_check_cmd = ""  # last check that ran and failed, with no passing run since
            failing_check_epoch = -1  # workspace state it failed on: an edit since then makes it stale
            failing_check_strict = False  # True when failing check had named test failures or matched plan verify_command
            unknown_check_cmd = ""  # a check run behind `|`, `;`, `||`: it "succeeded", nobody knows what the tests said
            unknown_check_epoch = -1
            last_check_missing_tool = False
            applied_edit_uuids: set[str] = set()
            empty_nudges = 0
            action_nudges = 0
            truncation_nudges = 0
            executed_any_tool = False
            recent_failure_notes: list[str] = []
            team_failure_out = ""  # output of the last failing check, and where Prey located the fault:
            team_envelope = ""  # what a Prey team is told if this turn ends with that check still failing
            team_result: TeamResult | None = None
            discipline_metrics = TurnDisciplineMetrics()
            cache_read_tokens = 0
            cache_write_tokens = 0
            turn_cost_usd = 0.0
            prev_session_cost = float(self.db.get_state("total_cost_usd") or 0.0)
            p_in_rate = float(getattr(prov_cfg, "price_input_per_mtok", 0.0) or 0.0)
            p_out_rate = float(getattr(prov_cfg, "price_output_per_mtok", 0.0) or 0.0)
            p_cr_rate = float(getattr(prov_cfg, "price_cache_read_per_mtok", 0.0) or 0.0)
            p_cw_rate = float(getattr(prov_cfg, "price_cache_write_per_mtok", 0.0) or 0.0)

            for step in range(1, steps_limit + 1):
                resp = self.provider.chat(messages, tools=active_tools, temperature=0.1)
                tokens_in += resp.tokens_in
                tokens_out += resp.tokens_out
                step_cr = int(getattr(resp, "cache_read_tokens", 0) or 0)
                step_cw = int(getattr(resp, "cache_write_tokens", 0) or 0)
                cache_read_tokens += step_cr
                cache_write_tokens += step_cw
                turn_cost_usd += estimate_cost_usd(
                    model_key,
                    resp.tokens_in,
                    resp.tokens_out,
                    cache_read=step_cr,
                    cache_write=step_cw,
                    price_in=p_in_rate,
                    price_out=p_out_rate,
                    price_cache_read=p_cr_rate,
                    price_cache_write=p_cw_rate,
                )
                if (
                    self.config.budgets.max_turn_cost_usd > 0.0
                    and turn_cost_usd >= self.config.budgets.max_turn_cost_usd
                ):
                    final_reply = (
                        f"[COST_CAP_REACHED] Turn stopped at ${turn_cost_usd:.4f} "
                        f"(limit ${self.config.budgets.max_turn_cost_usd:.4f})."
                    )
                    break
                if (
                    self.config.budgets.max_session_cost_usd > 0.0
                    and (prev_session_cost + turn_cost_usd) >= self.config.budgets.max_session_cost_usd
                ):
                    final_reply = (
                        f"[SESSION_COST_CAP_REACHED] Session stopped at ${prev_session_cost + turn_cost_usd:.4f} "
                        f"(limit ${self.config.budgets.max_session_cost_usd:.4f})."
                    )
                    break

                if getattr(resp, "truncated", False) and resp.tool_calls and truncation_nudges < 2 and step < steps_limit:
                    # The reply hit the output limit while writing a tool call: its arguments are incomplete.
                    # Running it could write half a file, so it is dropped and the model is told why.
                    truncation_nudges += 1
                    messages.append({"role": "assistant", "content": resp.content or "(reply cut by the output limit)"})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "[OUTPUT_TRUNCATED] Your last reply hit the output limit, so its tool call was "
                                "dropped. Send a smaller change: prefer `fs.edit` or `fs.replace_lines` to "
                                "rewriting a whole file."
                            ),
                        }
                    )
                    continue

                clean_resp_content, step_next = extract_next_step(resp.content)
                if step_next:
                    active_next_step = step_next
                clean_resp_content, inline_plan = extract_inline_plan(clean_resp_content)
                if inline_plan is not None:
                    plan_holder["active"] = inline_plan
                clean_resp_content, prey_dirs = extract_tarantula_prey(clean_resp_content)
                step_prey_notes = prey.apply_directives(prey_dirs)
                for solve_probe in prey.pop_pending_solve_probes():
                    sp_cmd = solve_probe["command"]
                    sp_out, sp_outcome = self._harness_check(
                        sp_cmd,
                        30,
                        active_themes,
                        open_errors,
                        learned_errors,
                        files_touched,
                        trace_events,
                        extra_learn_tokens,
                        timeline,
                        step,
                    )
                    sp_passed = sp_outcome == "passed"
                    step_prey_notes.append(prey.resolve_solve_probe(solve_probe["node_id"], passed=sp_passed, detail=sp_out))
                    sp_key = self._check_identity(sp_cmd, str((plan_holder["active"] or {}).get("verify_command") or ""))[0]
                    if sp_passed:
                        open_checks.pop(sp_key, None)
                        if not failing_check_cmd or self._check_identity(failing_check_cmd)[0] == sp_key:
                            failing_check_cmd = next(reversed(open_checks.values()), "")
                            failing_check_strict = bool(failing_check_cmd)
                    elif sp_outcome == "failed":
                        failing_check_cmd, failing_check_epoch = sp_cmd, tracker.state_epoch
                        failing_check_strict = True
                        open_checks[sp_key] = sp_cmd
                if mutant is not None:
                    clean_resp_content, step_mut_dirs = extract_tarantula_mutant(clean_resp_content)
                    if step_mut_dirs:
                        collected_mutant_dirs.extend(step_mut_dirs)

                if not resp.tool_calls:
                    draft = clean_resp_content.strip()
                    if not draft and empty_nudges < 1 and step < steps_limit:
                        empty_nudges += 1
                        discipline_metrics.premature_stop_nudges += 1
                        messages.append({"role": "assistant", "content": ""})
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    "[CONTINUE] Your last response was empty. Either call the next needed tool "
                                    "or write your concise final answer followed by `<spider_pair>`."
                                ),
                            }
                        )
                        continue
                    draft = draft or "(Empty response)"
                    if (
                        self.config.budgets.require_verify_after_edit
                        and not executed_any_tool
                        and _request_requires_action(user_request)
                        and action_nudges < 1
                        and step < steps_limit
                    ):
                        action_nudges += 1
                        discipline_metrics.premature_stop_nudges += 1
                        messages.append({"role": "assistant", "content": draft})
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    "[ACTION_REQUIRED] You have not executed any tool yet. "
                                    "Perform the requested edit, MCP call, or test via tools now before replying."
                                ),
                            }
                        )
                        continue
                    # Before anything is asked of the model: can the harness settle a stale/unchecked check itself?
                    plan_vcmd_now = str((plan_holder["active"] or {}).get("verify_command") or "").strip()
                    if _is_trivial_command(plan_vcmd_now):
                        plan_vcmd_now = ""
                    final_cmd = ""
                    if (
                        self.config.verify.final_check
                        and final_checks_run < 2
                        and step < steps_limit
                    ):
                        edits_unchecked = (bool(files_touched) or self._moved_unlisted) and last_verified_epoch < last_edit_epoch
                        if failing_check_cmd and failing_check_epoch != tracker.state_epoch:
                            final_cmd = failing_check_cmd  # failed, and the web moved since: check whether it passes now
                        elif edits_unchecked and not (failing_check_cmd and failing_check_epoch == tracker.state_epoch):
                            final_cmd = self._known_verify_command(plan_holder["active"], files_touched)
                        elif (
                            plan_vcmd_now
                            and not failing_check_cmd
                            and executed_any_tool
                            and _request_requires_action(user_request)
                            and passed_at.get(self._check_identity(plan_vcmd_now, plan_vcmd_now)[0]) != tracker.state_epoch
                        ):
                            final_cmd = plan_vcmd_now
                    if final_cmd:
                        final_checks_run += 1
                        final_key, final_core, _, _ = self._check_identity(final_cmd, plan_vcmd_now)
                        f_out, f_outcome = self._harness_check(
                            final_core,
                            None,
                            active_themes,
                            open_errors,
                            learned_errors,
                            files_touched,
                            trace_events,
                            extra_learn_tokens,
                            timeline,
                            step,
                        )
                        harness_rerun = f_outcome
                        harness_rerun_cmd = final_core
                        tampered = (
                            self._rewritten_tests(timeline, tests_before, tests_before_complete)
                            if strict_checks and not tests_may_change
                            else []
                        )
                        if f_outcome == "passed" and not tampered:
                            last_verified_epoch = tracker.state_epoch
                            performed_verified_action = True
                            passed_at[final_key] = tracker.state_epoch
                            timeline.mark_verified(
                                step=step,
                                msg_index=len(messages) + 1,
                                root=self.paths.root,
                                files_touched=files_touched,
                                verify_cmd=final_core,
                                prey_snapshot=prey.snapshot_state(),
                            )
                            prey.mark_requirements_verified(final_core, tracker.state_epoch)
                            prey.on_verified_success(command=final_core)
                            open_checks.pop(final_key, None)
                            if not failing_check_cmd or self._check_identity(failing_check_cmd, plan_vcmd_now)[0] == final_key:
                                failing_check_cmd = next(reversed(open_checks.values()), "")
                                failing_check_epoch = tracker.state_epoch if failing_check_cmd else failing_check_epoch
                                failing_check_strict = bool(failing_check_cmd)
                                last_check_missing_tool = False
                        elif f_outcome == "failed":
                            failing_check_cmd, failing_check_epoch = final_core, tracker.state_epoch
                            failing_check_strict = True
                            open_checks[final_key] = final_core
                            team_failure_out = f_out
                            failing_tests_fc = extract_failing_test_names(f_out)
                            prey.reconcile_test_failures(
                                failing_tests_fc,
                                final_core,
                                output=f_out,
                                files_touched=files_touched,
                            )
                            fc_class = classify_exec_failure(f_out, final_core)
                            fc_env = prey.envelop_failure(
                                output=f_out,
                                command=final_core,
                                active_themes=active_themes,
                                files_touched=files_touched,
                                failure_class=fc_class,
                            )
                            if fc_env:
                                team_envelope = fc_env
                            if _request_requires_action(user_request):
                                check_nudges += 1
                                discipline_metrics.difficulty_signals += 1
                                messages.append({"role": "assistant", "content": draft})
                                extra_fc = f"\n{fc_env}" if fc_env else ""
                                messages.append(
                                    {
                                        "role": "user",
                                        "content": (
                                            f"[CHECK_FAILING] Before accepting your answer the harness ran `{final_core}`: "
                                            f"it fails.\n{_output_tail(f_out)}{extra_fc}\n"
                                            "Continue: fix it; the harness will run it again. If something outside "
                                            "your control blocks you, say exactly what in your final answer."
                                        ),
                                    }
                                )
                                continue

                    # P2: Replay any declared replayable requirement preys whose proof became stale.
                    stale_reqs = (
                        prey.stale_requirement_nodes(tracker.state_epoch)
                        if (self.config.verify.final_check and step < steps_limit)
                        else []
                    )
                    if stale_reqs:
                        timeline.reap_all_remaining("requirement_probe")
                    req_failed_blk: list[str] = []
                    for req_node in stale_reqs[:3]:
                        req_key, req_core, _, _ = self._check_identity(req_node.verify_command, plan_vcmd_now)
                        r_out, r_outcome = self._harness_check(
                            req_core,
                            30,
                            active_themes,
                            open_errors,
                            learned_errors,
                            files_touched,
                            trace_events,
                            extra_learn_tokens,
                            timeline,
                            step,
                        )
                        tampered_req = (
                            self._rewritten_tests(timeline, tests_before, tests_before_complete)
                            if strict_checks and not tests_may_change
                            else []
                        )
                        if r_outcome == "passed" and not tampered_req:
                            prey.record_requirement_result(req_node.id, True, tracker.state_epoch)
                            open_checks.pop(req_key, None)
                            passed_at[req_key] = tracker.state_epoch
                            performed_verified_action = True
                        elif r_outcome == "failed":
                            prey.record_requirement_result(req_node.id, False, tracker.state_epoch, r_out)
                            failing_check_cmd, failing_check_epoch = req_core, tracker.state_epoch
                            failing_check_strict = True
                            open_checks[req_key] = req_core
                            req_failed_blk.append(f"- Requirement `{req_node.goal}` (`{req_core}`):\n{_output_tail(r_out, lines=12, chars=900)}")
                    if req_failed_blk and check_nudges < 1 and _request_requires_action(user_request) and step < steps_limit:
                        check_nudges += 1
                        discipline_metrics.difficulty_signals += 1
                        messages.append({"role": "assistant", "content": draft})
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    "[CHECK_FAILING] Requirement probe(s) failed at turn end:\n"
                                    + "\n".join(req_failed_blk)
                                    + "\nFix the failing requirement(s) and re-run verification."
                                ),
                            }
                        )
                        continue

                    # "Current" = the check failed on the files as they are now (no edit since).
                    check_is_current = bool(failing_check_cmd) and failing_check_epoch == tracker.state_epoch
                    if strict_checks and failing_check_cmd and not check_is_current:
                        check_is_current = not files_touched and not self._moved_unlisted or last_verified_epoch >= last_edit_epoch
                    if (
                        self.config.budgets.require_verify_after_edit
                        and check_is_current
                        and check_nudges < 1
                        and step < steps_limit
                        and _request_requires_action(user_request)
                    ):
                        # Asking to "run the check" would be answered by the duplicate guard: it just ran.
                        check_nudges += 1
                        discipline_metrics.difficulty_signals += 1
                        messages.append({"role": "assistant", "content": draft})
                        extra_missing = (
                            " (Note: the verification command failed with a missing executable/tool: "
                            "install it if allowed, run an available alternative check, or deliver the solution "
                            "and state plainly what could not be verified.)"
                            if last_check_missing_tool
                            else ""
                        )
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    f"[CHECK_FAILING] `{failing_check_cmd}` failed and no later run of it passed "
                                    "(another check passing does not close it: run this one again)."
                                    f"{extra_missing} "
                                    "If the request asks for a fix, continue now: read the failure, change the "
                                    "code, run the check again. If you were only asked to report, give your "
                                    "final answer and say plainly that the check still fails."
                                ),
                            }
                        )
                        continue
                    verify_cmd = self._known_verify_command(plan_holder["active"], files_touched)
                    if (
                        self.config.budgets.require_verify_after_edit
                        and not check_is_current
                        and files_touched
                        and last_verified_epoch < last_edit_epoch
                        and verify_cmd  # nothing to ask for when no check is known: the turn ends unverified
                        and verify_nudges < 1
                        and step < steps_limit
                    ):
                        verify_nudges += 1
                        discipline_metrics.premature_stop_nudges += 1
                        messages.append({"role": "assistant", "content": draft})
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    f"[VERIFY_REQUIRED] You modified {', '.join(files_touched)} without running a "
                                    f"passing `exec` check after your last edit. Run `{verify_cmd}` via `exec` now, "
                                    f"then give your final answer with `<spider_pair>...</spider_pair>`.\n"
                                    f"{just_in_time_hint('missing_verify')}"
                                ),
                            }
                        )
                        continue
                    if (
                        prey.has_pending_revisit()
                        and prey_revisit_nudges < 1
                        and step < steps_limit
                        and _request_requires_action(user_request)
                    ):
                        prey_revisit_nudges += 1
                        discipline_metrics.difficulty_signals += 1
                        messages.append({"role": "assistant", "content": draft})
                        messages.append({"role": "user", "content": prey.pending_revisit_summary()})
                        continue
                    reasons: list[str] = []
                    said_unfinished = _UNFINISHED_RE.search(draft)
                    if self.config.budgets.continue_on_unfinished and said_unfinished:
                        reasons.append(f'your answer says the work is not complete ("{said_unfinished.group(0)}")')
                    if self.config.verify.before_finish and not self.interactive:
                        asks = _ASKS_USER_RE.search(draft)
                        if asks:
                            reasons.append(
                                f'your answer hands the next move to a user ("{asks.group(0)}"), '
                                "and nobody will answer: this run is not interactive"
                            )
                        unchecked = (bool(files_touched) or self._moved_unlisted) and last_verified_epoch < last_edit_epoch
                        if unchecked and not failing_check_cmd:
                            reasons.append(
                                "nothing has checked what you changed: read the request again and "
                                "check each thing it asks for with a command"
                            )
                    can_nudge_more = unfinished_nudges == 0 or (
                        unfinished_nudges < 2 and len(tracker.records) > last_unfinished_tool_count
                    )
                    if (
                        reasons
                        and not check_is_current
                        and check_nudges == 0
                        and verify_nudges == 0
                        and prey_revisit_nudges == 0
                        and can_nudge_more
                        and step < steps_limit
                        and _request_requires_action(user_request)
                    ):
                        unfinished_nudges += 1
                        last_unfinished_tool_count = len(tracker.records)
                        messages.append({"role": "assistant", "content": draft})
                        prefix_tag = "[BEFORE_FINISH] [UNFINISHED]" if said_unfinished else "[BEFORE_FINISH]"
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    f"{prefix_tag} " + "; ".join(reasons) + ". You still have steps: carry on until "
                                    "it is done and checked. If something outside your control blocks you, say "
                                    "exactly what and stop."
                                ),
                            }
                        )
                        continue
                    final_reply = draft
                    break

                asst_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": clean_resp_content,
                    "tool_calls": [
                        {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
                        for tc in resp.tool_calls
                    ],
                }
                t_blocks = getattr(resp, "thinking_blocks", None)
                if t_blocks:
                    asst_msg["thinking_blocks"] = list(t_blocks)
                messages.append(asst_msg)
                step_asst_idx = len(messages) - 1

                for tc_idx, tc in enumerate(resp.tool_calls):
                    is_last_tc = tc_idx == len(resp.tool_calls) - 1
                    t_name = tc.name.strip().lower()
                    t_args = tc.arguments or {}
                    if t_name == "fs" and isinstance(t_args, dict) and t_args.get("path"):
                        norm_p = self._workspace_relative(t_args["path"])
                        if isinstance(tc.arguments, dict):
                            tc.arguments["path"] = norm_p
                    t_act = str(t_args.get("action") or "").strip().lower()
                    is_mutating_fs = t_name == "fs" and t_act in {"edit", "write", "replace_lines"}

                    if (
                        self.config.budgets.require_plan
                        and tier_cfg["enforce_plan_gate"]
                        and plan_holder["active"] is None
                        and is_mutating_fs
                    ):
                        inline_vcmd = str(t_args.get("verify_command") or "").strip()
                        rel_path = str(t_args.get("path") or "").strip()
                        is_noncode_mutant = (
                            mutant is not None
                            and mutant_task_type in {"tabular", "document"}
                            and rel_path
                            and not _is_test_path(rel_path)
                            and Path(rel_path).suffix.lower()
                            not in {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".dart"}
                        )
                        if inline_vcmd:
                            plan_holder["active"] = {
                                "steps": [f"Edit {rel_path or 'file'} and verify"],
                                "verify_command": inline_vcmd,
                            }
                        elif is_noncode_mutant or (
                            rel_path and suggest_verify_command(self.db, self.paths.root, [rel_path]) is None
                        ):
                            # No test is known for this file: an explicit plan would add a call for nothing.
                            # (Decided from the workspace, not from English keywords in the request.)
                            plan_holder["active"] = {
                                "steps": [f"Edit {rel_path}"],
                                "verify_command": "",
                            }
                        else:
                            gate_uuid = tracker.new_uuid()
                            gate_msg = (
                                "[PLAN_REQUIRED] Call the `plan` tool first (with 2-5 `steps` and a "
                                "`verify_command`) before editing files."
                            )
                            if is_last_tc and active_next_step:
                                gate_msg += f"\n[NEXT_STEP] {active_next_step}"
                            wrapped = format_tool_envelope(gate_uuid, tc.name, gate_msg)
                            consecutive_failures += 1
                            recent_failure_notes.append(f"{tc.name}: [PLAN_REQUIRED]")
                            trace_events.append(
                                {
                                    "type": "tool_call",
                                    "tool": tc.name,
                                    "call_uuid": gate_uuid,
                                    "launched": False,
                                    "status": "plan_required",
                                    "args": t_args,
                                    "output": wrapped,
                                }
                            )
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc.id,
                                    "name": tc.name,
                                    "content": wrapped,
                                }
                            )
                            continue

                    # A `verify_command` such as `pytest | tail -40` would report the status of `tail`. The harness
                    # runs this command itself, so it runs the check alone and says so: same rule as for `exec`.
                    fs_check_note = ""
                    if t_name == "fs" and isinstance(tc.arguments, dict):
                        v_key = "verify_command" if t_args.get("verify_command") else (
                            "command" if t_act in {"verify", "verify_command", "test"} and t_args.get("command") else ""
                        )
                        v_raw = str(t_args.get(v_key) or "") if v_key else ""
                        v_op = _exit_code_masked(v_raw) if v_raw else ""
                        v_head = _unmasked_head(v_raw) if v_op else ""
                        if v_head and not _exit_code_masked(v_head) and self._is_check_command(v_head, declared=False):
                            tc.arguments[v_key] = v_head
                            fs_check_note = (
                                f"\n[CHECK_RERUN] `{v_op}` would have hidden the exit status of the check: the harness "
                                f"ran `{v_head}` alone."
                            )

                    dup = tracker.check_duplicate(tc.name, tc.arguments, provider_call_id=tc.id)
                    if dup is not None:
                        consecutive_duplicates += 1
                        discipline_metrics.duplicate_blocks += 1
                        recent_failure_notes.append(f"{tc.name}: duplicate of {dup.call_uuid}")
                        rec, wrapped = tracker.record_blocked(
                            turn_number=turn_number,
                            step_number=step,
                            tool_name=tc.name,
                            arguments=tc.arguments,
                            provider_call_id=tc.id,
                            original=dup,
                            original_mutated=dup.call_uuid in applied_edit_uuids,
                        )
                        inner = parse_tool_envelope(wrapped)
                        if inner is not None:
                            hint_kind = (
                                "duplicate_exec"
                                if tc.name == "exec"
                                else ("duplicate_fs" if tc.name == "fs" else "duplicate")
                            )
                            extra_notes = "\n" + just_in_time_hint(hint_kind)
                            if consecutive_duplicates >= 2:
                                extra_notes += _BLOCKED_PIVOT_PROMPT
                            if is_last_tc and active_next_step:
                                extra_notes += f"\n[NEXT_STEP] {active_next_step}"
                            if is_last_tc and step_prey_notes:
                                extra_notes += "\n" + "\n".join(step_prey_notes)
                            wrapped = format_tool_envelope(
                                inner[0], inner[1], inner[2] + extra_notes
                            )
                        self.db.record_tool_call(rec)
                        trace_events.append(
                            {
                                "type": "tool_call",
                                "tool": tc.name,
                                "call_uuid": rec.call_uuid,
                                "launched": False,
                                "status": rec.status,
                                "duplicate_of_uuid": dup.call_uuid,
                                "args": tc.arguments,
                                "output": wrapped,
                            }
                        )
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "name": tc.name,
                                "content": wrapped,
                            }
                        )
                        continue

                    consecutive_duplicates = 0
                    call_uuid = tracker.new_uuid()
                    raw_out, status, mutated_workspace, auto_verified = self._execute_tool(
                        tc,
                        active_themes=active_themes,
                        open_errors=open_errors,
                        learned_errors=learned_errors,
                        files_touched=files_touched,
                        trace_events=trace_events,
                        token_acc=extra_learn_tokens,
                        plan_holder=plan_holder,
                        web_tool=web_tool,
                        timeline=timeline,
                        step=step,
                        msg_index=step_asst_idx,
                    )
                    executed_any_tool = True
                    if t_name == "plan" and plan_holder["active"] and plan_holder["active"].get("requirements"):
                        prey.register_requirements(plan_holder["active"].get("requirements"), current_epoch=tracker.state_epoch)
                    if mutated_workspace:
                        prey.note_action(f"edited {files_touched[-1] if files_touched else 'workspace'} (step {step})")
                    elif t_name == "exec":
                        prey.note_action(f"ran {str(t_args.get('command') or '')[:45]} (step {step})")
                    if fs_check_note:
                        raw_out = f"{raw_out}{fs_check_note}"
                    check_head = ""
                    ran_to_an_exit_code = status == "succeeded" or (status == "failed" and raw_out.startswith("exit_code="))
                    plan_vcmd = str((plan_holder["active"] or {}).get("verify_command") or "")
                    if t_name == "exec" and ran_to_an_exit_code and not t_args.get("background") and not t_args.get("keep"):
                        asked_cmd = str(t_args.get("command") or "")
                        mask_op = _exit_code_masked(asked_cmd)
                        _, core_cand, is_hid, is_cuttable = self._check_identity(asked_cmd, plan_vcmd)
                        head = core_cand if (mask_op and is_hid and is_cuttable and self.config.verify.rerun_hidden_checks) else ""
                        if head and self._counts_as_verification(
                            head, declared=bool(plan_vcmd) and _cmd_key(head) == _cmd_key(plan_vcmd)
                        ):
                            v_out, v_status = self._harness_check(
                                head,
                                t_args.get("timeout"),
                                active_themes,
                                open_errors,
                                learned_errors,
                                files_touched,
                                trace_events,
                                extra_learn_tokens,
                                timeline,
                                step,
                            )
                            if v_status != "not_run":
                                check_head = head
                                whole_failed = status == "failed"
                                if v_status == "passed":
                                    auto_verified = True
                                    status = "succeeded"
                                    raw_out = (
                                        f"{raw_out}\n[CHECK_RERUN] `{mask_op}` hid the exit status, so the harness ran "
                                        f"`{head}` alone: it passes."
                                        + (" (The non-zero exit above came from the rest of your command.)" if whole_failed else "")
                                    )
                                else:
                                    status = "failed"
                                    raw_out = (
                                        f"{v_out}\n[CHECK_RERUN] `{mask_op}` hid the status of the check"
                                        + ("" if whole_failed else ": your command exited 0 only because of it")
                                        + f". Run alone, `{head}` FAILS (output above)."
                                    )
                    if mutant is not None and raw_out:
                        observed_turn_parts.append(raw_out)
                    tracker.remember_output(call_uuid, raw_out)
                    rec = tracker.record_launched(
                        turn_number=turn_number,
                        step_number=step,
                        call_uuid=call_uuid,
                        tool_name=tc.name,
                        arguments=tc.arguments,
                        provider_call_id=tc.id,
                        status=status,
                        mutated_workspace=mutated_workspace,
                    )
                    self.db.record_tool_call(rec)

                    if (
                        redactor is not None
                        and self.config.privacy.learn_from_project_data
                        and (mutated_workspace or t_name == "exec")
                        and callable(getattr(redactor, "learn_from_root", None))
                    ):
                        redactor.learn_from_root(
                            self.paths.root, max_values=self.config.privacy.learn_max_values
                        )
                    if mutated_workspace:
                        last_edit_epoch = tracker.state_epoch
                        applied_edit_uuids.add(call_uuid)
                    if t_name == "fs" and t_act == "read":
                        rel_read = norm_rel(str(t_args.get("path") or ""))
                        if rel_read and rel_read in preinjected_complete_files and rel_read not in files_touched:
                            discipline_metrics.redundant_complete_reads += 1
                            raw_out = f"{raw_out}\n{just_in_time_hint('redundant_read')}"
                    exec_cmd = check_head or str(t_args.get("command") or "")
                    is_verifying_exec = (
                        t_name == "exec"
                        and status == "succeeded"
                        and not t_args.get("background")
                        and not t_args.get("keep")
                        and self._counts_as_verification(
                            exec_cmd, declared=bool(plan_vcmd) and _cmd_key(exec_cmd) == _cmd_key(plan_vcmd)
                        )
                    )
                    if (
                        t_name == "exec"
                        and status == "succeeded"
                        and not is_verifying_exec
                        and not t_args.get("background")
                        and not t_args.get("keep")
                        and _exit_code_masked(exec_cmd)
                        and not _NOT_CUTTABLE_RE.search(exec_cmd)
                        and (
                            (bool(plan_vcmd) and _cmd_key(exec_cmd) == _cmd_key(plan_vcmd))
                            or any(self._is_check_command(part, declared=False) for part in _simple_commands(exec_cmd))
                        )
                    ):
                        unknown_check_cmd, unknown_check_epoch = exec_cmd, tracker.state_epoch
                        raw_out = (
                            f"{raw_out}\n[NOT_A_VERIFICATION] `{_exit_code_masked(exec_cmd)}` hides the exit status of the "
                            "check: this command succeeds whatever the tests say. Run the check alone (use "
                            "`2>&1` or a file redirection if the output is long), then read its exit code."
                        )
                    made_progress = False
                    passing_cmd = check_head or (
                        str(t_args.get("verify_command") or t_args.get("command") or "")
                        if auto_verified
                        else exec_cmd
                    )
                    rewritten_tests_loop = (
                        self._rewritten_tests(timeline, tests_before, tests_before_complete)
                        if strict_checks and (is_verifying_exec or auto_verified) and not tests_may_change
                        else []
                    )
                    if rewritten_tests_loop:
                        raw_out = (
                            f"{raw_out}\n[TESTS_CHANGED] `{passing_cmd}` passes, but existing test file(s) were "
                            f"changed in this turn: {', '.join(rewritten_tests_loop)}. The request did not ask for that, "
                            "so this run does not count as a verification. Restore the tests and fix the code, "
                            "or say plainly in your answer why the tests had to change."
                        )
                    elif is_verifying_exec or auto_verified:
                        unknown_check_cmd = ""  # a real check ran since: the state is known again
                        last_verified_epoch = tracker.state_epoch
                        performed_verified_action = True
                        passed_key = self._check_identity(passing_cmd, plan_vcmd)[0]
                        passed_at[passed_key] = tracker.state_epoch
                        prey.mark_requirements_verified(passing_cmd, tracker.state_epoch)
                        prey_ok_msg = prey.on_verified_success(command=passing_cmd, strict=strict_checks)
                        timeline.mark_verified(
                            step=step,
                            msg_index=len(messages) + 1,
                            root=self.paths.root,
                            files_touched=files_touched,
                            verify_cmd=passing_cmd,
                            prey_snapshot=prey.snapshot_state(),
                        )
                        if not strict_checks:
                            open_checks.clear()
                            failing_check_cmd = ""
                            failing_check_strict = False
                            last_check_missing_tool = False
                        else:
                            open_checks.pop(passed_key, None)
                            if (
                                not failing_check_cmd
                                or not failing_check_strict
                                or self._check_identity(failing_check_cmd, plan_vcmd)[0] == passed_key
                            ):
                                failing_check_cmd = next(reversed(open_checks.values()), "")
                                failing_check_epoch = tracker.state_epoch if failing_check_cmd else failing_check_epoch
                                failing_check_strict = bool(failing_check_cmd)
                                last_check_missing_tool = False
                        if prey_ok_msg:
                            raw_out = f"{raw_out}\n{prey_ok_msg}"
                    elif status == "failed":
                        # Remember a check that ran and failed (not a refused or empty command).
                        fs_vcmd = (
                            str(t_args.get("verify_command") or t_args.get("command") or "").strip()
                            if t_name == "fs"
                            else ""
                        )
                        is_fs_verify_fail = (
                            t_name == "fs"
                            and t_act in {"verify", "verify_command", "test"}
                            and bool(fs_vcmd)
                            and raw_out.startswith("exit_code=")
                        )
                        is_exec_fail = t_name == "exec" and not t_args.get("background") and raw_out.startswith("exit_code=")
                        failing_tests = extract_failing_test_names(raw_out) if (is_exec_fail or mutated_workspace or is_fs_verify_fail) else []
                        cmd_used = fs_vcmd if (mutated_workspace or is_fs_verify_fail) else exec_cmd
                        is_verify_cmd = False
                        if (
                            is_exec_fail
                            and self._counts_as_verification(
                                exec_cmd, declared=bool(plan_vcmd) and _cmd_key(exec_cmd) == _cmd_key(plan_vcmd)
                            )
                        ):
                            is_verify_cmd = True
                        elif mutated_workspace and fs_vcmd and self._counts_as_verification(fs_vcmd, declared=True):
                            is_verify_cmd = True
                        elif is_fs_verify_fail and self._counts_as_verification(
                            fs_vcmd, declared=bool(plan_vcmd) and _cmd_key(fs_vcmd) == _cmd_key(plan_vcmd)
                        ):
                            is_verify_cmd = True
                        is_strict_verify = is_verify_cmd and (
                            bool(failing_tests)
                            or (bool(plan_vcmd) and _cmd_key(cmd_used) == _cmd_key(plan_vcmd))
                            or (mutated_workspace and bool(fs_vcmd))
                        )
                        if is_verify_cmd:
                            failing_check_cmd = cmd_used
                            failing_check_epoch = tracker.state_epoch
                            failing_check_strict = is_strict_verify
                            open_checks[self._check_identity(cmd_used, plan_vcmd)[0]] = cmd_used
                            team_failure_out = raw_out
                            low_out = raw_out.lower()
                            last_check_missing_tool = (
                                "exit_code=127" in raw_out
                                or "command not found" in low_out
                                or "no such file or directory" in low_out
                            )
                        if (
                            not mutated_workspace
                            and t_name in {"fs", "plan"}
                            and raw_out.startswith(("Error fs.", "Error plan:"))
                        ):
                            discipline_metrics.malformed_tool_args += 1
                            if any(k in raw_out for k in ("target", "replacement", "start_line")):
                                raw_out = f"{raw_out}\n{just_in_time_hint('missing_target')}"
                        if is_exec_fail or mutated_workspace or is_fs_verify_fail:
                            probe_only = (
                                t_name == "exec"
                                and is_exec_fail
                                and not t_args.get("background")
                                and not is_verify_cmd
                                and not mutated_workspace
                                and raw_out.startswith("exit_code=")
                                and _is_probe_command(exec_cmd)
                            )
                            if not probe_only:
                                failure_class = classify_exec_failure(raw_out, cmd_used) if (is_exec_fail or is_fs_verify_fail) else "test_failure"
                                progressed, newly_solved, remaining_tests = prey.reconcile_test_failures(
                                    failing_tests,
                                    cmd_used if is_strict_verify else "",
                                    output=raw_out,
                                    files_touched=files_touched,
                                )
                                if progressed:
                                    made_progress = True
                                    consecutive_failures = 0
                                    prog_banner = (
                                        f"\n[PREY_PROGRESS] Fixed {len(newly_solved)} failing test(s) "
                                        f"({', '.join(newly_solved)}). Remaining ({len(remaining_tests)}): "
                                        f"{', '.join(remaining_tests)}. Keep your previous edit and fix the remaining failure(s)."
                                    )
                                    raw_out = f"{raw_out}{prog_banner}"
                                trace_data = (
                                    self._trace_failing_check(cmd_used)
                                    if prey.wants_trace(cmd_used, failing_tests)
                                    else None
                                )
                                prey_cmd_arg = cmd_used if (is_strict_verify or (failure_class in _SYSTEM_FAILURE_CLASSES and bool(cmd_used))) else ""
                                envelop_blk = prey.envelop_failure(
                                    trace=trace_data,
                                    output=raw_out,
                                    command=prey_cmd_arg,
                                    active_themes=active_themes,
                                    files_touched=files_touched,
                                    failure_class=failure_class,
                                )
                                if progressed:
                                    timeline.mark_progress(
                                        step=step,
                                        msg_index=len(messages) + 1,
                                        root=self.paths.root,
                                        files_touched=files_touched,
                                        verify_cmd=cmd_used,
                                        prey_snapshot=prey.snapshot_state(),
                                    )
                                if envelop_blk:
                                    raw_out = f"{raw_out}\n{envelop_blk}"
                                    team_envelope = envelop_blk

                    if status == "failed":
                        probe_cmd = str(t_args.get("command") or "") if t_name == "exec" and not t_args.get("background") else ""
                        declared_vcmd = str((plan_holder["active"] or {}).get("verify_command") or "")
                        neutral_failure = (
                            bool(probe_cmd)
                            and raw_out.startswith("exit_code=")
                            and _is_probe_command(probe_cmd)
                            and not (declared_vcmd and _cmd_key(probe_cmd) == _cmd_key(declared_vcmd))
                        ) or (
                            t_name == "fs"
                            and raw_out.startswith("Tool error `fs`:")
                            and ("outside workspace" in raw_out or "Relative path required" in raw_out)
                        )
                        if made_progress:
                            consecutive_failures = 0
                        elif mutated_workspace:
                            # Edit succeeded and auto_verify produced a fresh failure traceback: do not rewind it.
                            consecutive_failures = 1
                        elif not neutral_failure:
                            consecutive_failures += 1
                        if not neutral_failure:
                            first_err_line = (raw_out.splitlines()[0] if raw_out else "failed")[:140]
                            recent_failure_notes.append(f"{tc.name}: {first_err_line}")
                            if consecutive_failures >= 2:
                                raw_out += _BLOCKED_PIVOT_PROMPT
                    else:
                        consecutive_failures = 0

                    if is_last_tc and step_prey_notes:
                        raw_out += "\n" + "\n".join(step_prey_notes)
                    if is_last_tc and active_next_step:
                        raw_out += f"\n[NEXT_STEP] {active_next_step}"

                    wrapped = format_tool_envelope(call_uuid, tc.name, raw_out)
                    trace_events.append(
                        {
                            "type": "tool_call",
                            "tool": tc.name,
                            "call_uuid": call_uuid,
                            "launched": True,
                            "status": status,
                            "args": tc.arguments,
                            "output": wrapped,
                        }
                    )
                    if self.on_event is not None:
                        self.on_event({"step": step, "tool": tc.name, "args": tc.arguments, "status": status})
                    tool_msg: dict[str, Any] = {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": tc.name,
                        "content": wrapped,
                    }
                    if self._pending_images:
                        # Keep only the newest picture in message history so base64 payloads stay bounded.
                        for prev_msg in messages:
                            prev_msg.pop("images", None)
                        tool_msg["images"] = list(self._pending_images)
                        self._pending_images.clear()
                    messages.append(tool_msg)

                if (
                    (consecutive_failures >= 2 or consecutive_duplicates >= 2)
                    and timeline.rewinds_count < 2
                    and step < steps_limit
                ):
                    failed_summary = " | ".join(recent_failure_notes[-2:]) or "Repeated loop failure."
                    err_sig = extract_error_signature(failed_summary) or failed_summary[:160]
                    theme_slug = active_themes[0] if active_themes else "general"
                    self.theme_memory.record_open_error(
                        paths=self.paths,
                        db=self.db,
                        theme_slug=theme_slug,
                        signature=err_sig,
                        context_detail=f"Preserved before 4D time rewind at step {step}: {failed_summary[:220]}",
                    )
                    # Rewinding the conversation while leaving the dead branch's edits on disk shows the
                    # model a history that no longer matches the workspace: put the files back as well.
                    restored_to_verified = timeline.latest_restore_is_verified()
                    restored_verify_cmd = timeline.latest_verified_command()
                    restored_prey_snap = timeline.latest_restore_prey_snapshot()
                    restored_files = timeline.rollback_files(
                        self.paths.root, to_verified=True, reap=False, keep_created=True
                    )
                    kept_created = list(timeline.last_kept_created)
                    if restored_files or kept_created:
                        if restored_files:
                            tracker.state_epoch += 1  # the workspace changed: identical reads may run again
                        kept = set(timeline.verified_files())
                        files_touched[:] = [f for f in files_touched if f in kept or f in kept_created]
                        plan_vcmd_rw = str((plan_holder["active"] or {}).get("verify_command") or "")
                        same_check = (
                            not strict_checks
                            or not failing_check_cmd
                            or (
                                bool(restored_verify_cmd)
                                and self._check_identity(restored_verify_cmd, plan_vcmd_rw)[0]
                                == self._check_identity(failing_check_cmd, plan_vcmd_rw)[0]
                            )
                        )
                        if kept_created:
                            # Unverified newly created files stay on disk: keep edits/checks unchecked so end-of-turn re-run settles it.
                            if restored_files:
                                last_edit_epoch = tracker.state_epoch
                            if failing_check_cmd:
                                failing_check_epoch = tracker.state_epoch - 1 if restored_files else tracker.state_epoch
                        elif restored_to_verified and same_check:
                            last_edit_epoch = last_verified_epoch if kept else -1
                            if failing_check_cmd:
                                open_checks.pop(self._check_identity(failing_check_cmd, plan_vcmd_rw)[0], None)
                            failing_check_cmd = next(reversed(open_checks.values()), "")
                            failing_check_epoch = tracker.state_epoch if failing_check_cmd else failing_check_epoch
                            failing_check_strict = bool(failing_check_cmd)
                        else:
                            # Rolled back to an unverified progress checkpoint or an unrelated check anchor: stay unverified.
                            last_edit_epoch = tracker.state_epoch if kept else -1
                            if failing_check_cmd:
                                failing_check_epoch = tracker.state_epoch
                    rw_plan_note = ""
                    if plan_holder["active"] is not None:
                        rw_vcmd = plan_holder["active"].get("verify_command")
                        rw_plan_note = (
                            "Your plan is still active"
                            + (f" (verify: `{rw_vcmd}`)" if rw_vcmd else "")
                            + "; do not call `plan` again."
                        )
                    pruned = timeline.rewind_messages(
                        messages,
                        failed_summary=failed_summary,
                        pivot_prompt=_BLOCKED_PIVOT_PROMPT,
                        restored_files=restored_files,
                        kept_files=kept_created,
                        plan_note=rw_plan_note,
                    )
                    prey.on_rewind(snapshot=restored_prey_snap)
                    for m in messages:
                        if m.get("role") == "assistant" and "thinking_blocks" in m:
                            m.pop("thinking_blocks", None)
                    trace_events.append(
                        {
                            "type": "time_rewind",
                            "tool": "timeline",
                            "output": f"Pruned {pruned} dead-branch message(s); preserved: {failed_summary}",
                        }
                    )
                    consecutive_failures = 0
                    consecutive_duplicates = 0
                    recent_failure_notes.clear()
                else:
                    self._compact_mid_loop_messages(messages, files_touched=files_touched)
            else:
                final_reply = (
                    "Maximum step limit reached. See the turn detailed log for the full trace."
                )

            # Last resort: the turn is ending and a real check still fails. A Prey team (coordinator, worker,
            # checker: three sessions with different rights) gets a budget of its own. Nothing here runs when
            # the single agent succeeded, so a turn that goes well costs exactly what it did before.
            cost_capped = final_reply.startswith(("[COST_CAP_REACHED]", "[SESSION_COST_CAP_REACHED]"))
            if (
                self.config.prey.enabled
                and self.config.prey.team == "last_resort"
                and failing_check_cmd
                and failing_check_strict
                and not cost_capped
                and _request_requires_action(user_request)
            ):
                check_was_current = failing_check_epoch == tracker.state_epoch

                def _team_account(resp: Any) -> None:
                    nonlocal tokens_in, tokens_out, cache_read_tokens, cache_write_tokens, turn_cost_usd
                    tokens_in += resp.tokens_in
                    tokens_out += resp.tokens_out
                    r_cr = int(getattr(resp, "cache_read_tokens", 0) or 0)
                    r_cw = int(getattr(resp, "cache_write_tokens", 0) or 0)
                    cache_read_tokens += r_cr
                    cache_write_tokens += r_cw
                    turn_cost_usd += estimate_cost_usd(
                        model_key,
                        resp.tokens_in,
                        resp.tokens_out,
                        cache_read=r_cr,
                        cache_write=r_cw,
                        price_in=p_in_rate,
                        price_out=p_out_rate,
                        price_cache_read=p_cr_rate,
                        price_cache_write=p_cw_rate,
                    )

                def _team_may_call() -> bool:
                    budgets = self.config.budgets
                    if budgets.max_turn_cost_usd > 0.0 and turn_cost_usd >= budgets.max_turn_cost_usd:
                        return False
                    return not (
                        budgets.max_session_cost_usd > 0.0
                        and (prev_session_cost + turn_cost_usd) >= budgets.max_session_cost_usd
                    )

                solo_files = list(files_touched)
                kept_verified = set(timeline.verified_files())
                team_result = PreyTeam(
                    self,
                    turn_number=turn_number,
                    timeline=timeline,
                    tracker=tracker,
                    web_tool=web_tool,
                    active_themes=active_themes,
                    account=_team_account,
                    may_call=_team_may_call,
                    step_base=steps_limit,
                ).convene(
                    request=user_request,
                    check=failing_check_cmd,
                    failure_output=team_failure_out,
                    envelope=team_envelope,
                    tried=list(recent_failure_notes),
                    solo_files=solo_files,
                    allow_test_edit=_request_allows_test_edit(user_request),
                )
                trace_events.append({"type": "prey_team", "tool": "prey_team", "output": team_result.report})
                if team_result.status in {"accepted", "objection"}:
                    # The single agent's unverified edits were put aside; what is on disk is the team's change.
                    files_touched[:] = [f for f in solo_files if f in kept_verified] + [
                        f for f in team_result.files if f not in kept_verified
                    ]
                    last_edit_epoch = tracker.state_epoch
                    team_key = self._check_identity(team_result.check)[0] if team_result.check else ""
                    if team_key:
                        open_checks.pop(team_key, None)
                    failing_check_cmd = ""
                    failing_check_strict = False
                    unknown_check_cmd = ""
                    if team_result.status == "accepted":
                        last_verified_epoch = tracker.state_epoch
                        performed_verified_action = True
                        passed_at[team_key] = tracker.state_epoch
                        prey.on_verified_success(command=team_result.check)
                elif check_was_current:
                    # The files are back as the single agent left them: its check is failing on this state.
                    failing_check_epoch = tracker.state_epoch
                final_reply = f"{team_result.report}\n\nBefore the team was convened, the single agent ended with:\n{final_reply}"

            if harness_rerun == "failed" and failing_check_cmd and "it still fails" not in final_reply:
                rerun_note = (
                    f"[CHECK_RERUN] The harness re-ran `{harness_rerun_cmd or failing_check_cmd}` "
                    "on the files as the turn left them: it still fails."
                )
                trace_events.append({"type": "check_rerun", "tool": "harness", "output": rerun_note})
                final_reply = f"{final_reply}\n{rerun_note}"

            tokens_in += extra_learn_tokens[0]
            tokens_out += extra_learn_tokens[1]

            clean_reply, final_next = extract_next_step(final_reply)
            clean_reply, final_plan = extract_inline_plan(clean_reply)
            if final_plan is not None and plan_holder["active"] is None:
                plan_holder["active"] = final_plan
            clean_reply, final_prey_dirs = extract_tarantula_prey(clean_reply)
            prey.apply_directives(final_prey_dirs)
            if mutant is not None:
                clean_reply, final_mut_dirs = extract_tarantula_mutant(clean_reply)
                if final_mut_dirs:
                    collected_mutant_dirs.extend(final_mut_dirs)
                if self.config.mutant.mode == "learn" and collected_mutant_dirs:
                    mutant_events = mutant.apply_feedback(
                        collected_mutant_dirs,
                        observed_text="\n".join(observed_turn_parts),
                        active_themes=active_themes,
                        turn_number=turn_number,
                        redactor=redactor,
                    )
            clean_reply, inline_pair = extract_inline_pair(clean_reply)
            if (not clean_reply.strip() or clean_reply.strip() == "(Empty response)") and inline_pair:
                clean_reply = (
                    str(inline_pair.get("done_summary") or "").strip()
                    or str(inline_pair.get("request_summary") or "").strip()
                    or clean_reply
                )

            if final_next:
                active_next_step = final_next
            elif inline_pair is not None:
                rem_next = str(inline_pair.get("remaining") or "").strip()
                active_next_step = rem_next or None

            if active_next_step and active_next_step.lower() not in {"none", "done", "completed", "n/a"}:
                self.db.set_state("next_step", active_next_step)
            else:
                self.db.delete_state("next_step")

            if inline_pair and inline_pair.get("blockers"):
                blk_theme = active_themes[0] if active_themes else "general"
                for blk in inline_pair["blockers"]:
                    blk_str = str(blk).strip()
                    if blk_str:
                        self.theme_memory.record_open_error(
                            paths=self.paths,
                            db=self.db,
                            theme_slug=blk_theme,
                            signature=blk_str[:180],
                            context_detail=f"Blocker reported in turn {turn_number:04d} <spider_pair>.",
                        )

            # Sync edited/created files: reuse AI keywords at 0 tokens if already AI-indexed,
            # and run AI keyword generation only for new/fallback files.
            if files_touched:
                needs_ai_files: list[str] = []
                refresh_only_files: list[str] = []
                for rel in files_touched:
                    row = self.db.get_file_row(rel)
                    if row is None or row["keyword_origin"] != "ai":
                        needs_ai_files.append(rel)
                    else:
                        refresh_only_files.append(rel)
                if refresh_only_files:
                    # Keep existing AI keywords and update sha256/imports/edges deterministically
                    self.indexer.sync(
                        self.paths,
                        self.db,
                        self.config,
                        provider=None,
                        target_files=refresh_only_files,
                    )
                if needs_ai_files:
                    post_sync = self.indexer.sync(
                        self.paths,
                        self.db,
                        self.config,
                        provider=(self.provider if self.config.budgets.ai_index else None),
                        target_files=needs_ai_files,
                        batch_size=8,
                    )
                    tokens_in += post_sync.tokens_in
                    tokens_out += post_sync.tokens_out

            secret_vars = tuple(self.config.configured_secret_env_vars())
            summary_card, sum_in, sum_out = self.compaction.finalize_turn(
                paths=self.paths,
                db=self.db,
                provider=self.provider,
                turn_number=turn_number,
                user_request=user_request,
                trace_events=trace_events,
                final_reply=clean_reply,
                files_touched=files_touched,
                active_themes=active_themes,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                tokens_saved_est=tokens_saved_est,
                extra_env_vars=secret_vars,
                inline_summary=inline_pair,
            )
            tokens_in += sum_in
            tokens_out += sum_out

            global_res: GlobalCompactResult | None = None
            active_tokens_now = estimate_tokens(
                self.compaction.build_session_memory_block(
                    self.paths, self.db, keep_last=self.config.budgets.keep_recent_summaries
                )
            )
            every_n = max(1, self.config.budgets.global_compact_every_turns)
            if (
                active_tokens_now >= self.config.budgets.global_compact_tokens
                or turn_number % every_n == 0
            ):
                global_res = self.compaction.global_compact(
                    paths=self.paths,
                    db=self.db,
                    provider=self.provider,
                    keep_last=self.config.budgets.keep_recent_summaries,
                    min_llm_tokens=250,
                )
                tokens_in += global_res.tokens_in
                tokens_out += global_res.tokens_out

            timeline.reap_all_remaining("turn_end")
            kept_pids = [rec.pid for rec in timeline.kept_processes()]
            edits_verified = (not files_touched and not self._moved_unlisted) or last_verified_epoch >= last_edit_epoch
            if strict_checks and not failing_check_cmd and open_checks:
                failing_check_cmd = next(reversed(open_checks.values()))
            check_still_failing = bool(failing_check_cmd) and (
                strict_checks or failing_check_epoch == tracker.state_epoch
            )
            check_unknown = bool(unknown_check_cmd) and unknown_check_epoch == tracker.state_epoch and not check_still_failing
            unverified_prey = prey.unverified_nodes()
            deferred_list = prey.deferred_goals()
            # Any tool can rewrite a test (`exec`, a script): compare the files themselves, not only `fs` edits.
            changed_on_disk = (
                test_files_changed_since(self.paths.root, tests_before, tests_before_complete)
                if executed_any_tool
                else []
            )
            touched_tests = sorted(
                {norm_rel(f) for f in files_touched if _is_test_path(f) or is_test_guard_path(f)}
                | set(changed_on_disk)
            )
            unauthorized_tests = (
                touched_tests if (touched_tests and not tests_may_change) else []
            )
            team_objects = team_result is not None and team_result.status == "objection"
            turn_verified = (
                edits_verified
                and not team_objects
                and not check_still_failing
                and not check_unknown
                and not deferred_list
                and not unverified_prey
                and not unauthorized_tests
            )
            failing_check_out = failing_check_cmd if check_still_failing else unknown_check_cmd if check_unknown else (
                next((n.verify_command for n in unverified_prey if n.verify_command), "")
                if (edits_verified and unverified_prey)
                else ""
            )
            if unauthorized_tests:
                note = f"[TESTS_MODIFIED] Modified test file(s) without request: {', '.join(unauthorized_tests)}"
                if note not in clean_reply:
                    clean_reply = f"{clean_reply}\n{note}".strip()
            prey.finalize_turn()
            self.scaffold.record_turn(
                self.db,
                model_key,
                discipline_metrics,
                self.config.scaffold,
                initial_tier=initial_tier,
                executed_tool=executed_any_tool,
                verified=turn_verified,
                performed_verified_action=performed_verified_action,
            )
            pii_after = int(getattr(redactor, "total_redactions", 0)) if redactor else 0
            try:
                prev_cost = float(self.db.get_state("total_cost_usd") or 0.0)
                prev_cr = int(self.db.get_state("total_cache_read_tokens") or 0)
                prev_cw = int(self.db.get_state("total_cache_write_tokens") or 0)
                self.db.set_state("total_cost_usd", f"{prev_cost + turn_cost_usd:.8f}")
                self.db.set_state("total_cache_read_tokens", str(prev_cr + cache_read_tokens))
                self.db.set_state("total_cache_write_tokens", str(prev_cw + cache_write_tokens))
            except (TypeError, ValueError):
                pass
            return TurnResult(
                turn_number=turn_number,
                reply=clean_reply,
                summary_card=summary_card,
                files_touched=files_touched,
                active_themes=active_themes,
                learned_errors=learned_errors,
                tool_executions=list(tracker.records),
                plan=plan_holder["active"],
                next_step=active_next_step,
                rewinds=timeline.rewinds_count,
                processes_reaped=list(timeline.reaped_pids),
                processes_kept=kept_pids,
                global_compacted=global_res,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                tokens_saved_est=tokens_saved_est,
                pii_redacted_count=max(0, pii_after - pii_before),
                verified=turn_verified,
                unverified_files=[] if edits_verified else list(files_touched),
                failing_check=failing_check_out,
                harness_rerun=harness_rerun,
                tests_modified=unauthorized_tests,
                tests_changed=unauthorized_tests,
                scaffold_tier=active_tier,
                prey_nodes_count=len(prey.nodes),
                deferred_prey=deferred_list,
                mutant_task_type=mutant_task_type,
                mutant_events=mutant_events,
                trace_events=list(trace_events),
                team=team_result.as_dict() if team_result is not None else None,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                cost_usd=round(turn_cost_usd, 6),
            )
        finally:
            if timeline is not None:
                timeline.reap_all_remaining("turn_end")
            self.mcp.close()
