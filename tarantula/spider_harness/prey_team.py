"""Prey team: three role sessions with different rights, convened when the single agent gives up.

The single agent stays the default. When a turn is about to end with its check still failing, the
harness can hand the hunt to a team, with a budget of its own:

- a **coordinator** reads the code and hands out hypotheses. It cannot write and has no shell;
- a **worker** takes one hypothesis. It may write only the files of its assignment, through `fs`;
  what it runs in a shell cannot change the project;
- a **checker** reads the diff and runs what it wants, and cannot write anything.

Three rules make this more than three prompts:

1. Rights are enforced where the tools run (`SpiderAgent._run_fs`, `_run_exec`, `_sandbox_argv`), not
   asked for in a prompt. A shell command of a role runs in a sandbox whose writes are thrown away
   by the kernel; with no such sandbox, roles get no shell at all.
2. Nobody certifies their own work. The worker cannot declare success: the harness re-runs the check
   that was failing (the coordinator cannot replace it), then a wider one to catch regressions, and
   only then does the checker look at the diff.
3. A session knows exactly what its incoming links say. A link is a stored message from one session
   to another (brief, assignment, gate result, verdict); the first message of a role session is built
   from the links that reach it and from nothing else, so `spider prey sessions` shows what each role
   was told. A later turn hunting the same check is linked to the earlier hunt and told what failed.

Standard library only.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .config import is_sensitive_path, norm_rel, scrub_secrets
from .prey import _cmd_key_norm, _is_test_path, extract_failing_test_names, is_test_guard_path
from .prey_trace import unittest_invocation
from .tool_tracker import format_tool_envelope

if TYPE_CHECKING:  # pragma: no cover
    from .agent import SpiderAgent

READ_FS_ACTIONS = frozenset({"read", "search"})
WRITE_FS_ACTIONS = frozenset({"write", "edit", "replace_lines"})

_SEAL_SKIP_DIRS = frozenset({
    ".git", ".spider", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".tox", "dist", "build", "target", ".idea", ".vscode",
})
_SEAL_MAX_FILES = 6000
_SEAL_KEEP_FILE_BYTES = 256_000
_SEAL_KEEP_TOTAL_BYTES = 24_000_000


@dataclass(slots=True)
class RolePolicy:
    """What one role session may do. Consulted by the agent's own tool code while the session runs."""

    role: str
    tools: frozenset[str]
    write_paths: frozenset[str] = frozenset()
    exec_mode: str = "none"  # "none" | "readonly"
    sandbox_workspace: str = ""  # "overlay" | "ro": how the kernel keeps a shell command from writing; "" = it cannot
    max_steps: int = 6
    denials: list[str] = field(default_factory=list)

    def _deny(self, what: str, why: str) -> str:
        self.denials.append(what)
        return f"[ROLE_DENIED] The {self.role} may not {what}: {why}"

    def deny_tool(self, name: str) -> str | None:
        if name in self.tools:
            return None
        return self._deny(f"use `{name}`", f"its tools are {', '.join(sorted(self.tools))}.")

    def deny_fs(self, action: str, rel: str) -> str | None:
        if action in READ_FS_ACTIONS:
            return None
        if action in WRITE_FS_ACTIONS:
            if rel and rel in self.write_paths:
                return None
            if not self.write_paths:
                return self._deny(f"write `{rel}`", "this role has no write access. Say what should change instead.")
            return self._deny(
                f"write `{rel}`",
                f"it is not one of the assigned files ({', '.join(sorted(self.write_paths))}). "
                "If the fix belongs elsewhere, say so in your reply instead of editing.",
            )
        return self._deny(f"call fs `{action or '?'}`", "only read, search and (for a worker) edits of assigned files.")

    def deny_exec(self, cmd: str, background: bool) -> str | None:
        if self.exec_mode != "readonly":
            return self._deny("run commands", "this role reads files only (`fs` read/search).")
        if not self.sandbox_workspace:
            return self._deny(
                "run commands",
                "no read-only sandbox works on this machine, so no role gets a shell. The harness runs the check itself.",
            )
        if background:
            return self._deny("start background processes", "a role session must leave nothing running.")
        return None

    def describe(self) -> str:
        """One line for the audit: who enforces what."""
        if self.write_paths:
            writes = f"writes {len(self.write_paths)} assigned file(s) through fs (refused elsewhere by the harness)"
        else:
            writes = "no write (refused by the harness)"
        if self.exec_mode != "readonly":
            shell = "no shell"
        elif self.sandbox_workspace == "overlay":
            shell = "shell in a throwaway overlay (kernel: nothing it writes reaches the disk)"
        elif self.sandbox_workspace == "ro":
            shell = "shell on a read-only workspace (kernel)"
        else:
            shell = "no shell (no read-only sandbox here)"
        return f"{writes}; {shell}"


@dataclass(slots=True)
class Assignment:
    goal: str
    files: list[str]
    check: str = ""
    notes: list[str] = field(default_factory=list)

    def text(self) -> str:
        lines = [f"goal: {self.goal}", f"files: {', '.join(self.files)}"]
        if self.check:
            lines.append(f"also must pass: {self.check}")
        return "\n".join(lines)


@dataclass(slots=True)
class RoleOutcome:
    session_id: int
    final_text: str = ""
    all_text: str = ""
    steps: int = 0
    tool_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    stopped: str = "replied"  # "replied" | "step_limit" | "budget"


@dataclass(slots=True)
class TeamResult:
    """What a convened team did, for the turn that convened it."""

    status: str  # accepted | objection | rejected | no_assignment | nothing_to_hunt | not_convened | budget
    reason: str = ""
    check: str = ""
    lead_session: int = 0
    sessions: list[int] = field(default_factory=list)
    files: list[str] = field(default_factory=list)  # changed by the team and left on disk
    model_calls: int = 0
    enforcement: str = ""
    report: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "check": self.check,
            "lead_session": self.lead_session,
            "sessions": list(self.sessions),
            "files": list(self.files),
            "model_calls": self.model_calls,
            "enforcement": self.enforcement,
        }


_ASSIGN_RE = re.compile(r"<prey_assign>(.*?)</prey_assign>", re.DOTALL | re.IGNORECASE)
_FIELD_RE = re.compile(r"^\s*(goal|files?|check)\s*[:=]\s*(.*)$", re.IGNORECASE)
_VERDICT_RE = re.compile(r"VERDICT\s*[:=]\s*\**\s*(ACCEPT|REJECT)\b\**[\s:—–\-]*(.*)", re.IGNORECASE)
_PYTEST_RE = re.compile(r"^\s*((?:\S*python[\d.]*\s+(?:-\S+\s+)*-m\s+)?(?:\S*/)?pytest)\b(.*)$", re.DOTALL)


def parse_assignments(text: str) -> list[dict[str, str]]:
    """Raw `<prey_assign>` blocks of a coordinator reply, in order. Nothing is trusted yet."""
    out: list[dict[str, str]] = []
    for block in _ASSIGN_RE.findall(text or ""):
        item = {"goal": "", "files": "", "check": ""}
        last = ""
        for line in block.strip().splitlines():
            m = _FIELD_RE.match(line)
            if m:
                last = "files" if m.group(1).lower().startswith("file") else m.group(1).lower()
                item[last] = (item[last] + " " + m.group(2)).strip()
            elif last == "goal" and line.strip():
                item["goal"] = (item["goal"] + " " + line.strip()).strip()
        out.append(item)
    return out


def parse_verdict(text: str) -> tuple[str, str]:
    """`("accept" | "reject" | "", reason)` from a checker reply: the last verdict line wins."""
    found = _VERDICT_RE.findall(text or "")
    if not found:
        return "", ""
    word, reason = found[-1]
    return word.lower(), reason.strip().strip("*").strip()[:600]


def derive_wide_check(check: str, root: Path) -> str:
    """A wider command than `check`, covering the tests stored beside the failing ones, or "".

    `python -m unittest tests.test_x.TestA.test_b` becomes a discovery of the folder that holds
    `tests/test_x.py`; `pytest tests/test_x.py::test_b` becomes `pytest tests`. Anything else: no guess.
    """
    parsed = unittest_invocation(check, root)
    if parsed is not None:
        interpreter, args = parsed
        targets = [a for a in args if not a.startswith("-")]
        if not targets or targets[0] == "discover":
            return ""
        folders: list[str] = []
        for target in targets:
            folder = _unittest_target_folder(target, root)
            if folder is None:
                return ""
            if folder not in folders:
                folders.append(folder)
        if len(folders) != 1:
            return ""
        start = folders[0]
        importable = start == "." or (root / start / "__init__.py").is_file()
        cmd = f"{interpreter} -m unittest discover -s {shlex.quote(start)}"
        return cmd + " -t ." if importable and start != "." else cmd
    m = _PYTEST_RE.match((check or "").strip())
    if m and not any(op in check for op in ("&&", "||", "|", ";", "`", "$(", "\n", "<", ">")):
        try:
            args = shlex.split(m.group(2))
        except ValueError:
            return ""
        paths = [a.split("::", 1)[0] for a in args if not a.startswith("-")]
        folders = sorted({(Path(p).parent.as_posix() or ".") if (root / p).is_file() else p for p in paths if (root / p).exists()})
        if len(folders) != 1 or not paths or all((root / p).is_dir() for p in paths):
            return ""
        return f"{m.group(1)} {shlex.quote(folders[0])} -q"
    return ""


def _unittest_target_folder(target: str, root: Path) -> str | None:
    """Folder (relative to `root`) of the test file a unittest target names, or None."""
    if target.endswith(".py") or "/" in target:
        fp = root / target
        return (Path(target).parent.as_posix() or ".") if fp.is_file() else None
    parts = target.split(".")
    for cut in range(len(parts), 0, -1):
        rel = Path(*parts[:cut]).with_suffix(".py")
        if (root / rel).is_file():
            return rel.parent.as_posix() or "."
    return None


def _tail(text: str, max_chars: int = 1800) -> str:
    text = (text or "").strip()
    if len(text) <= max_chars:
        return text
    return "[... earlier output cut ...]\n" + text[-max_chars:]


def _clip(text: str, max_chars: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= max_chars else text[:max_chars] + "\n[... cut ...]"


class WorkspaceSeal:
    """Hashes of the workspace before a role session, to see afterwards what really changed.

    The rights of a role are enforced upstream; this is the backstop that checks them. Small files keep
    their bytes so that a change outside the allowed set can be put back, not only reported.
    """

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.hashes: dict[str, str] = {}
        self.kept: dict[str, bytes] = {}
        self.complete = True
        self._scan(self.hashes, self.kept)

    def _scan(self, hashes: dict[str, str], kept: dict[str, bytes] | None) -> None:
        kept_total = 0
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if d not in _SEAL_SKIP_DIRS)
            for name in sorted(filenames):
                fp = Path(dirpath) / name
                if len(hashes) >= _SEAL_MAX_FILES:
                    self.complete = False
                    return
                try:
                    if fp.is_symlink() or not fp.is_file():
                        continue
                    data = fp.read_bytes()
                except OSError:
                    continue
                rel = fp.relative_to(self.root).as_posix()
                hashes[rel] = hashlib.sha1(data).hexdigest()
                if kept is not None and len(data) <= _SEAL_KEEP_FILE_BYTES and kept_total + len(data) <= _SEAL_KEEP_TOTAL_BYTES:
                    kept[rel] = data
                    kept_total += len(data)

    def changed(self) -> list[str]:
        """Paths created, modified or deleted since the seal was taken."""
        now: dict[str, str] = {}
        self._scan(now, None)
        return sorted(p for p in set(now) | set(self.hashes) if now.get(p) != self.hashes.get(p))

    def put_back(self, rel: str) -> bool:
        """Restore one path to its sealed content. False when its bytes were not kept."""
        fp = self.root / rel
        if rel not in self.hashes:
            try:
                fp.unlink()
            except OSError:
                return False
            return True
        if rel not in self.kept:
            return False
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(self.kept[rel])
        return True


_COORDINATOR_SYSTEM = """You are the COORDINATOR of a Prey team inside the Spider harness.
A single agent tried to make a failing check pass and gave up. You do not fix anything yourself.
Your rights: read files (`fs` with action `read` or `search`) and query the project index (`ctx`). You have no
shell and no write access: such calls are refused.
Your job: decide where the fault most likely is and hand out at most {max_assign} assignment(s), most likely first.
Each assignment is ONE hypothesis. It goes to a worker who starts from a clean workspace, sees only what you write
plus the failure, and may write only the files you list (at most {max_files} per assignment, existing source files{tests_rule}).
Do not repeat what was already tried and failed. Spend few steps: read what the failure points at, then reply with:

<prey_assign>
goal: what to change and why, in one or two sentences; name the function
files: path/one.py, path/two.py
check: (optional) one more test command that must also pass
</prey_assign>

The harness itself re-runs `{check}` on the worker's result; you cannot replace that check."""

_WORKER_SYSTEM = """You are the WORKER of a Prey team inside the Spider harness. You received one assignment.
Your rights: read any file (`fs` read/search, `ctx`); write ONLY these files, with `fs` (edit, replace_lines, write):
{files}
{shell_rule}
Any other write is refused. Do not edit tests. Make the smallest change that fixes the cause.
You cannot declare the work verified: when your change is in place, reply in two or three lines with what you changed
and why. The harness then runs `{check}` itself, and a separate checker reviews your diff.
If you conclude that the fault is not in your files, say so plainly instead of forcing a change."""

_CHECKER_SYSTEM = """You are the CHECKER of a Prey team inside the Spider harness.
A worker changed files so that a failing check passes. The harness has already re-run the checks: they pass.
Your rights: read any file (`fs` read/search, `ctx`){shell_rule} You cannot write anything: such calls are refused.
Your job is what a passing test cannot tell: does the change fix the cause, or does it only silence the check?
Refuse a change that special-cases the values used by the test, swallows or hides the error, removes or weakens
behaviour that other code relies on, or touches things unrelated to the failure. Do not refuse for style.
Spend few steps, then reply with exactly one verdict line:
VERDICT: ACCEPT
or
VERDICT: REJECT: <the concrete defect, and what a correct fix must do instead>"""


class PreyTeam:
    """One team, for one failing check of one turn."""

    def __init__(
        self,
        agent: "SpiderAgent",
        *,
        turn_number: int,
        timeline: Any,
        tracker: Any,
        web_tool: Any,
        active_themes: list[str],
        account: Callable[[Any], None],
        may_call: Callable[[], bool],
        step_base: int = 0,
    ) -> None:
        self.agent = agent
        self.cfg = agent.config.prey
        self.db = agent.db
        self.root = agent.paths.root.resolve()
        self.turn_number = turn_number
        self.timeline = timeline
        self.tracker = tracker
        self.web_tool = web_tool
        self.active_themes = list(active_themes)
        self.account = account
        self.may_call = may_call
        self.step = step_base
        self.calls_left = max(0, int(self.cfg.team_max_calls))
        self.calls_made = 0
        self.readonly_mode = agent.role_readonly_mode()
        self.sessions: list[int] = []
        self.violations: list[str] = []

    # ---- sessions and links ----------------------------------------------------------------------

    def _open(self, role: str, policy: RolePolicy | None = None, subject: str = "") -> int:
        sid = self.db.create_prey_session(
            self.turn_number,
            role,
            subject=subject,
            enforcement=policy.describe() if policy is not None else "the turn's own agent and its harness",
            write_paths=sorted(policy.write_paths) if policy is not None else [],
        )
        self.sessions.append(sid)
        return sid

    def _link(self, src: int, dst: int, kind: str, payload: str) -> None:
        self.db.add_prey_link(src, dst, kind, scrub_secrets(payload))

    def brief(self, session_id: int) -> str:
        """The first message of a role session: its incoming links, in the order they were written."""
        parts: list[str] = []
        for link in self.db.list_prey_links(to_session=session_id):
            src = self.db.get_prey_session(int(link["from_session"])) or {}
            head = f"[{str(link['kind']).upper()} from session #{link['from_session']} ({src.get('role', '?')})]"
            parts.append(f"{head}\n{link['payload']}")
        return "\n\n".join(parts)

    # ---- one role session --------------------------------------------------------------------------

    def _tools_for(self, policy: RolePolicy) -> list[dict[str, Any]]:
        return [t for t in self.agent._active_tools("") if t["function"]["name"] in policy.tools]

    def _run_session(
        self,
        sid: int,
        policy: RolePolicy,
        system: str,
        *,
        require: re.Pattern[str] | None = None,
        closing_prompt: str = "",
    ) -> RoleOutcome:
        """Run one role session to its end. Its tool calls go through the agent's tools, under `policy`."""
        agent = self.agent
        outcome = RoleOutcome(session_id=sid)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": self.brief(sid)},
        ]
        tools = self._tools_for(policy)
        transcript: list[dict[str, Any]] = [{"role": "user", "content": messages[1]["content"]}]
        texts: list[str] = []
        seen: set[str] = set()
        scratch_files: list[str] = []
        scratch_errors: list[dict[str, Any]] = []
        scratch_learned: list[str] = []
        scratch_trace: list[dict[str, Any]] = []
        token_acc = [0, 0]
        plan_holder: dict[str, Any] = {"active": None}
        seal = WorkspaceSeal(self.root)

        def call_model(with_tools: bool) -> Any | None:
            if self.calls_left <= 0 or not self.may_call():
                outcome.stopped = "budget"
                return None
            resp = agent.provider.chat(messages, tools=tools if with_tools else None, temperature=0.1)
            self.calls_left -= 1
            self.calls_made += 1
            self.account(resp)
            outcome.steps += 1
            outcome.tokens_in += int(resp.tokens_in or 0)
            outcome.tokens_out += int(resp.tokens_out or 0)
            return resp

        previous_role = agent._role
        agent._role = policy
        try:
            finished = False
            for _ in range(max(1, policy.max_steps)):
                resp = call_model(True)
                if resp is None:
                    break
                text = (resp.content or "").strip()
                if text:
                    texts.append(text)
                if getattr(resp, "truncated", False) and resp.tool_calls:
                    messages.append({"role": "assistant", "content": text or "(reply cut by the output limit)"})
                    messages.append({"role": "user", "content": "[OUTPUT_TRUNCATED] That tool call was cut and dropped. Send a smaller one."})
                    transcript.append({"role": "assistant", "content": text, "note": "truncated tool call dropped"})
                    continue
                if not resp.tool_calls:
                    outcome.final_text = text
                    transcript.append({"role": "assistant", "content": text})
                    messages.append({"role": "assistant", "content": text})
                    finished = True
                    break
                asst: dict[str, Any] = {
                    "role": "assistant",
                    "content": text,
                    "tool_calls": [{"id": tc.id, "name": tc.name, "arguments": tc.arguments} for tc in resp.tool_calls],
                }
                blocks = getattr(resp, "thinking_blocks", None)
                if blocks:
                    asst["thinking_blocks"] = list(blocks)
                messages.append(asst)
                if text:
                    transcript.append({"role": "assistant", "content": text})
                for tc in resp.tool_calls:
                    self.step += 1
                    outcome.tool_calls += 1
                    call_uuid = self.tracker.new_uuid()
                    key = json.dumps([tc.name, tc.arguments, self.tracker.state_epoch], sort_keys=True, default=str)
                    if key in seen:
                        out, status, mutated = (
                            "[DUPLICATE] Same call on the same workspace state: its answer is above. "
                            "Do something else, or write your reply.",
                            "blocked",
                            False,
                        )
                    else:
                        seen.add(key)
                        before = len(policy.denials)
                        out, status, mutated, _verified = agent._execute_tool(
                            tc,
                            self.active_themes,
                            scratch_errors,
                            scratch_learned,
                            scratch_files,
                            scratch_trace,
                            token_acc,
                            plan_holder,
                            self.web_tool,
                            timeline=self.timeline,
                            step=self.step,
                            msg_index=2,
                        )
                        if len(policy.denials) > before:
                            status = "denied"
                        self.tracker.record_launched(
                            turn_number=self.turn_number,
                            step_number=self.step,
                            call_uuid=call_uuid,
                            tool_name=tc.name,
                            arguments=tc.arguments,
                            provider_call_id=tc.id,
                            status=status,
                            mutated_workspace=mutated,
                        )
                    transcript.append(
                        {"role": "tool", "tool": tc.name, "args": tc.arguments, "status": status, "output": _clip(out, 1500)}
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "name": tc.name,
                            "content": format_tool_envelope(call_uuid, tc.name, out),
                        }
                    )
            else:
                outcome.stopped = "step_limit"
            outcome.all_text = "\n".join(texts)
            needs_closing = bool(closing_prompt) and outcome.stopped != "budget" and (
                not finished or (require is not None and not require.search(outcome.all_text))
            )
            if needs_closing:
                # One last call without tools: a role that used its steps reading must still answer.
                messages.append({"role": "user", "content": closing_prompt})
                resp = call_model(False)
                if resp is not None:
                    text = (resp.content or "").strip()
                    outcome.final_text = text or outcome.final_text
                    texts.append(text)
                    transcript.append({"role": "user", "content": closing_prompt})
                    transcript.append({"role": "assistant", "content": text})
                    outcome.all_text = "\n".join(texts)
        finally:
            agent._role = previous_role

        # Backstop: whatever the rules above let through, nothing outside the allowed files may have changed.
        for rel in seal.changed():
            if rel in policy.write_paths:
                continue
            put_back = seal.put_back(rel)
            self.violations.append(rel)
            policy.denials.append(f"change `{rel}` (found after the session; {'put back' if put_back else 'could NOT be put back'})")
        self.db.finish_prey_session(
            sid,
            steps=outcome.steps,
            tool_calls=outcome.tool_calls,
            denied=len(policy.denials),
            tokens_in=outcome.tokens_in,
            tokens_out=outcome.tokens_out,
            transcript=_clip(scrub_secrets(json.dumps(transcript, ensure_ascii=False, default=str)), 80_000),
        )
        return outcome

    # ---- policies ----------------------------------------------------------------------------------

    def _policy(self, role: str, write_paths: list[str] | None = None) -> RolePolicy:
        cfg = self.cfg
        if role == "coordinator":
            return RolePolicy(role=role, tools=frozenset({"fs", "ctx"}), max_steps=cfg.team_coordinator_steps)
        shell = "readonly" if self.readonly_mode else "none"
        if role == "worker":
            return RolePolicy(
                role=role,
                tools=frozenset({"fs", "ctx", "exec"}),
                write_paths=frozenset(write_paths or []),
                exec_mode=shell,
                sandbox_workspace=self.readonly_mode,
                max_steps=cfg.team_worker_steps,
            )
        return RolePolicy(
            role="checker",
            tools=frozenset({"fs", "ctx", "exec"}),
            exec_mode=shell,
            sandbox_workspace=self.readonly_mode,
            max_steps=cfg.team_checker_steps,
        )

    def _shell_rule(self, for_worker: bool) -> str:
        if not self.readonly_mode:
            return (
                "You have no shell here: the harness runs the check for you after your reply."
                if for_worker
                else ". You have no shell here."
            )
        if for_worker:
            return (
                "Shell commands (`exec`) run in a sandbox whose writes are thrown away: use them to read and to run "
                "tests, never to change files."
            )
        return ", and run commands (`exec`): their writes are thrown away."

    # ---- assignments -------------------------------------------------------------------------------

    def validate_assignment(self, raw: dict[str, str], allow_tests: bool) -> Assignment | None:
        """Keep what the coordinator may hand out; every refusal is noted and ends up in the audit."""
        notes: list[str] = []
        files: list[str] = []
        for token in re.split(r"[,\s]+", raw.get("files", "")):
            token = token.strip().strip("`'\"")
            if not token:
                continue
            rel = norm_rel(token)
            try:
                target = self.agent._resolve_workspace_path(rel)
                rel = target.resolve().relative_to(self.root).as_posix()
            except (ValueError, OSError):
                notes.append(f"refused `{token}`: outside the workspace")
                continue
            first = rel.split("/", 1)[0]
            if first in {".spider", ".git"}:
                notes.append(f"refused `{rel}`: harness or repository data")
            elif is_sensitive_path(rel) and not self.agent.config.privacy.allow_sensitive_files:
                notes.append(f"refused `{rel}`: looks like a secrets file")
            elif not allow_tests and (_is_test_path(rel) or is_test_guard_path(rel)):
                notes.append(f"refused `{rel}`: a test file, and the request does not ask to change tests")
            elif target.is_dir() or not target.parent.is_dir():
                notes.append(f"refused `{rel}`: not a file in an existing folder")
            elif rel not in files:
                files.append(rel)
        if len(files) > self.cfg.team_max_files:
            notes.append(f"kept the first {self.cfg.team_max_files} files of {len(files)}")
            files = files[: self.cfg.team_max_files]
        if not files:
            return None
        check = (raw.get("check") or "").strip().strip("`")
        if check.lower() in {"none", "(optional)", "n/a", "-"}:
            check = ""
        if check and not self.agent._counts_as_verification(check, declared=False):
            notes.append(f"dropped extra check `{_clip(check, 80)}`: not a test command the harness knows")
            check = ""
        goal = _clip(raw.get("goal") or "Make the failing check pass.", 500)
        return Assignment(goal=goal, files=files, check=check, notes=notes)

    # ---- the harness gate --------------------------------------------------------------------------

    def _run_check(self, cmd: str, timeout: int) -> tuple[int | None, str]:
        return self.agent._run_capture(cmd, timeout)

    def _gate(
        self, check: str, extra: str, wide: str, base_wide_failing: set[str], base_wide_rc: int | None
    ) -> tuple[bool, str]:
        """Checks run by the harness on the worker's result. `(passed, what was run and what it said)`."""
        lines: list[str] = []
        for cmd in [check] + ([extra] if extra and _cmd_key_norm(extra) != _cmd_key_norm(check) else []):
            rc, out = self._run_check(cmd, 180)
            if rc != 0:
                state = "timed out or could not start" if rc is None else f"still fails (exit {rc})"
                return False, f"`{cmd}` {state}.\n{_tail(out, 1500)}"
            lines.append(f"`{cmd}`: passes")
        if wide:
            rc, out = self._run_check(wide, self.cfg.team_wide_check_seconds)
            if rc is None:
                lines.append(f"`{wide}`: did not finish in {self.cfg.team_wide_check_seconds}s, not counted")
            else:
                failing = set(extract_failing_test_names(out))
                new = sorted(failing - base_wide_failing)
                if new or (rc != 0 and base_wide_rc == 0):
                    named = ", ".join(new[:8]) or "(tests not named in the output)"
                    return False, (
                        f"Regression: `{wide}` passed these before the change and fails them now: {named}.\n{_tail(out, 1200)}"
                    )
                lines.append(
                    f"`{wide}`: no test that passed before fails now"
                    + (f" ({len(failing)} were already failing)" if failing else "")
                )
        return True, "\n".join(lines)

    # ---- files -------------------------------------------------------------------------------------

    def _read(self, rel: str) -> bytes | None:
        fp = self.root / rel
        try:
            return fp.read_bytes() if fp.is_file() else None
        except OSError:
            return None

    def _write(self, rel: str, data: bytes | None) -> None:
        fp = self.root / rel
        if data is None:
            if fp.is_file():
                fp.unlink()
            return
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(data)

    @staticmethod
    def _diff(rel: str, before: bytes | None, after: bytes | None) -> str:
        a = (before or b"").decode("utf-8", errors="replace").splitlines()
        b = (after or b"").decode("utf-8", errors="replace").splitlines()
        return "\n".join(difflib.unified_diff(a, b, fromfile=f"a/{rel}", tofile=f"b/{rel}", lineterm="", n=3))

    # ---- the hunt ----------------------------------------------------------------------------------

    def convene(
        self,
        *,
        request: str,
        check: str,
        failure_output: str,
        envelope: str,
        tried: list[str],
        solo_files: list[str],
        allow_test_edit: bool,
    ) -> TeamResult:
        cfg = self.cfg
        subject = _cmd_key_norm(check)
        lead = self._open("lead", subject=subject)
        result = TeamResult(status="rejected", check=check, lead_session=lead)
        result.enforcement = (
            {"overlay": "kernel overlay", "ro": "kernel read-only"}.get(self.readonly_mode, "no shell for roles")
            + " + harness write allowlist"
        )

        # The team starts from the last state that was verified (or the start of the turn): the dead ends
        # of the single agent are put aside, and put back if the team fails too.
        solo_state = {rel: self._read(rel) for rel in solo_files}
        self.timeline.rollback_files(self.root, to_verified=True, reap=False)
        self.tracker.state_epoch += 1
        clean: dict[str, bytes | None] = {}

        def restore_solo() -> None:
            for rel, data in clean.items():
                self._write(rel, data)
            for rel, data in solo_state.items():
                self._write(rel, data)
            self.tracker.state_epoch += 1

        settled = [False]

        def close(status: str, reason: str, files: list[str] | None = None) -> TeamResult:
            settled[0] = True
            result.status = status
            result.reason = reason
            result.files = list(files or [])
            result.sessions = list(self.sessions)
            result.model_calls = self.calls_made
            chain = " → ".join(
                f"#{s} {(self.db.get_prey_session(s) or {}).get('role', '?')}" for s in self.sessions if s != lead
            )
            head = {
                "accepted": f"accepted: `{check}` passes (run by the harness) and the checker accepted the change",
                "objection": f"NOT verified: `{check}` passes, but the checker objects",
                "rejected": "no accepted fix; the files are as the single agent left them",
                "no_assignment": "the coordinator named no file that may be assigned; nothing was changed",
                "nothing_to_hunt": "not needed",
                "not_convened": "not convened",
                "budget": "stopped by its call budget; the files are as the single agent left them",
            }.get(status, status)
            result.report = (
                f"[PREY_TEAM] {head}."
                + (f" {reason.rstrip('.')}." if reason else "")
                + (f" Changed: {', '.join(result.files)}." if result.files else "")
                + (f" Sessions: {chain}." if chain else "")
                + f" Model calls: {self.calls_made}. Audit: `spider prey sessions --turn {self.turn_number}`."
            )
            if self.violations:
                result.report += f" [ROLE_VIOLATION] changed outside an assignment and handled: {', '.join(self.violations)}."
            self.db.finish_prey_session(lead, status=status, report=_clip(result.report, 4000), steps=0)
            return result

        try:
            base_rc, base_out = self._run_check(check, 180)
            if base_rc is None:
                restore_solo()
                return close("not_convened", f"`{check}` timed out or could not start when the harness ran it.")
            if base_rc == 0:
                restore_solo()
                return close(
                    "nothing_to_hunt",
                    f"`{check}` passes on the last verified state: the turn's own unverified edits are what breaks it.",
                )
            failure_text = _tail(base_out or failure_output, 1800)

            wide = (cfg.team_wide_check or "").strip()
            if wide.lower() == "off":
                wide = ""
            elif not wide:
                wide = derive_wide_check(check, self.root)
            if wide and _cmd_key_norm(wide) == subject:
                wide = ""
            base_wide_failing: set[str] = set()
            base_wide_rc: int | None = None
            wide_note = "none (no wider command could be derived from the check)"
            if wide:
                base_wide_rc, wide_out = self._run_check(wide, cfg.team_wide_check_seconds)
                if base_wide_rc is None:
                    wide_note = f"`{wide}` did not finish in {cfg.team_wide_check_seconds}s: not used"
                    wide = ""
                else:
                    base_wide_failing = set(extract_failing_test_names(wide_out))
                    wide_note = f"`{wide}` ({len(base_wide_failing)} test(s) failing before any change)"

            # --- coordinator
            coord_policy = self._policy("coordinator")
            coord = self._open("coordinator", coord_policy, subject)
            brief = (
                f"Request of the user:\n{_clip(request, 1200)}\n\n"
                f"Failing check (re-run by the harness on a clean workspace just now):\n`{check}`\n\n"
                f"Its output:\n{failure_text}\n"
                + (f"\nWhere the harness thinks the fault is:\n{_clip(envelope, 3600)}\n" if envelope.strip() else "")
                + "\nWhat the single agent did before giving up (its edits were put aside):\n"
                + ("\n".join(f"- {t}" for t in tried[-8:]) if tried else "- nothing recorded")
                + (f"\n- files it edited: {', '.join(solo_files)}" if solo_files else "")
                + f"\n\nRegression check the harness will also run: {wide_note}."
            )
            self._link(lead, coord, "brief", brief)
            for old in self.db.earlier_prey_leads(subject, self.turn_number):
                self._link(
                    int(old["id"]),
                    coord,
                    "follows",
                    f"Turn {old['turn_number']} hunted the same check and ended `{old['status']}`:\n{_clip(str(old['report']), 1200)}",
                )
            tests_rule = "; tests may be assigned, the request allows it" if allow_test_edit else "; never a test file"
            coord_out = self._run_session(
                coord,
                coord_policy,
                _COORDINATOR_SYSTEM.format(
                    max_assign=cfg.team_max_assignments, max_files=cfg.team_max_files, tests_rule=tests_rule, check=check
                ),
                require=_ASSIGN_RE,
                closing_prompt=(
                    "[ASSIGNMENT_REQUIRED] No more tool calls. Reply now with your <prey_assign> block(s): "
                    "goal, files, optional check."
                ),
            )
            assignments: list[Assignment] = []
            refused: list[str] = []
            for raw in parse_assignments(coord_out.all_text):
                item = self.validate_assignment(raw, allow_test_edit)
                if item is None:
                    refused.append(f"an assignment with no assignable file ({_clip(raw.get('files', ''), 120) or 'no file'})")
                    continue
                refused.extend(item.notes)
                if len(assignments) < cfg.team_max_assignments:
                    assignments.append(item)
            coord_report = "\n\n".join(f"Assignment {i + 1}:\n{a.text()}" for i, a in enumerate(assignments)) or "No assignment."
            if refused:
                coord_report += "\nRefused by the harness: " + "; ".join(refused)
            self.db.finish_prey_session(
                coord, status="assigned" if assignments else "no_assignment", report=_clip(coord_report, 4000)
            )
            self._link(coord, lead, "report", coord_report)
            if not assignments:
                restore_solo()
                return close("budget" if coord_out.stopped == "budget" else "no_assignment", "; ".join(refused[:4]))

            # --- workers and checkers: one hypothesis after the other, each from the clean state
            objected: tuple[dict[str, bytes | None], list[str], str] | None = None
            last_reason = ""
            for a_idx, assignment in enumerate(assignments):
                feedback: tuple[int, str, str] | None = None  # (from session, link kind, payload)
                for round_no in range(1, cfg.team_max_rounds + 1):
                    if self.calls_left <= 0 or not self.may_call():
                        last_reason = "call budget spent"
                        break
                    for rel in assignment.files:
                        clean.setdefault(rel, self._read(rel))
                        self._write(rel, clean[rel])
                    self.tracker.state_epoch += 1
                    policy = self._policy("worker", assignment.files)
                    worker = self._open("worker", policy, subject)
                    self._link(coord, worker, "assignment", f"Assignment {a_idx + 1}, attempt {round_no}:\n{assignment.text()}")
                    self._link(
                        lead,
                        worker,
                        "failure",
                        f"The check the harness will run on your result:\n`{check}`\n\nIts current output:\n{failure_text}"
                        + (f"\n\nWhere the harness thinks the fault is:\n{_clip(envelope, 2400)}" if envelope.strip() else ""),
                    )
                    if feedback is not None:
                        self._link(feedback[0], worker, feedback[1], feedback[2])
                    worker_out = self._run_session(
                        worker,
                        policy,
                        _WORKER_SYSTEM.format(
                            files="\n".join(f"- {f}" for f in assignment.files),
                            shell_rule=self._shell_rule(True),
                            check=check,
                        ),
                    )
                    after = {rel: self._read(rel) for rel in assignment.files}
                    changed = [rel for rel in assignment.files if after[rel] != clean[rel]]
                    diff = "\n".join(self._diff(rel, clean[rel], after[rel]) for rel in changed)
                    note = _clip(worker_out.final_text or "(the worker gave no closing note)", 800)
                    if not changed:
                        last_reason = "the worker changed nothing"
                        self.db.finish_prey_session(worker, status="no_change", report=note)
                        self._link(worker, lead, "report", f"No change. {note}")
                        feedback = (lead, "gate", "Your previous attempt changed no file. If the fault is in your files, edit them.")
                        if worker_out.stopped == "budget":
                            break
                        continue
                    passed, gate_text = self._gate(check, assignment.check, wide, base_wide_failing, base_wide_rc)
                    self.tracker.state_epoch += 1
                    if not passed:
                        last_reason = _clip(gate_text.splitlines()[0], 240)
                        self.db.finish_prey_session(worker, status="refused_by_gate", report=_clip(f"{note}\n{gate_text}", 3000))
                        self._link(worker, lead, "report", f"Refused by the harness gate.\n{_clip(diff, 2500)}")
                        for rel in assignment.files:
                            self._write(rel, clean[rel])
                        feedback = (
                            lead,
                            "gate",
                            f"A previous attempt on this assignment was refused by the harness and removed:\n{gate_text}\n\n"
                            f"It was:\n{_clip(diff, 2500)}",
                        )
                        continue

                    # The checks pass. A separate session, which cannot write, says whether it is a fix.
                    checker_policy = self._policy("checker")
                    checker = self._open("checker", checker_policy, subject)
                    self.db.finish_prey_session(worker, status="submitted", report=note)
                    self._link(worker, checker, "submission", f"Worker's note:\n{note}\n\nDiff:\n{_clip(diff, 6000)}")
                    self._link(
                        lead,
                        checker,
                        "gate",
                        f"Request of the user:\n{_clip(request, 800)}\n\nThe check that was failing:\n`{check}`\n"
                        f"{_clip(failure_text, 900)}\n\nAssignment given to the worker:\n{assignment.text()}\n\n"
                        f"Checks run by the harness on the worker's result:\n{gate_text}",
                    )
                    checker_out = self._run_session(
                        checker,
                        checker_policy,
                        _CHECKER_SYSTEM.format(shell_rule=self._shell_rule(False)),
                        require=_VERDICT_RE,
                        closing_prompt="[VERDICT_REQUIRED] No more tool calls. Reply now with `VERDICT: ACCEPT` or `VERDICT: REJECT: <defect>`.",
                    )
                    verdict, why = parse_verdict(checker_out.all_text)
                    if verdict == "accept":
                        self.db.finish_prey_session(checker, status="accepted", report=_clip(checker_out.final_text, 1500))
                        self._link(checker, lead, "verdict", "ACCEPT")
                        self.db.finish_prey_session(worker, status="accepted", report=note)
                        return close("accepted", gate_text.replace("\n", "; "), changed)
                    why = why or ("the checker gave no verdict" if not verdict else "no reason given")
                    last_reason = f"checker: {_clip(why, 240)}"
                    self.db.finish_prey_session(
                        checker, status="rejected" if verdict else "no_verdict", report=_clip(checker_out.final_text, 1500)
                    )
                    self._link(checker, lead, "verdict", f"REJECT: {why}")
                    self.db.finish_prey_session(worker, status="objected", report=note)
                    objected = (dict(after), list(changed), why)
                    for rel in assignment.files:
                        self._write(rel, clean[rel])
                    feedback = (
                        checker,
                        "verdict",
                        f"A previous attempt passed the checks but the checker refused it:\n{why}\n\nIt was:\n{_clip(diff, 2500)}",
                    )
                if self.calls_left <= 0 or not self.may_call():
                    break

            if objected is not None and cfg.team_on_objection == "keep_unverified":
                # It passes every check the harness has, and a reviewer says it is not a fix: a human decides.
                for rel, data in clean.items():
                    self._write(rel, data)
                kept, changed, why = objected
                for rel, data in kept.items():
                    self._write(rel, data)
                self.tracker.state_epoch += 1
                return close("objection", f"Objection: {why}", changed)
            restore_solo()
            spent = self.calls_left <= 0 or not self.may_call()
            return close("budget" if spent and not last_reason.startswith("checker") else "rejected", f"Last refusal: {last_reason}." if last_reason else "")
        finally:
            if not settled[0]:
                # An error or an interruption in the middle of the hunt: never leave the single agent's
                # work put aside, nor half a worker's change on disk.
                restore_solo()
                self.db.finish_prey_session(lead, status="aborted", report="The team was interrupted; files put back.")
