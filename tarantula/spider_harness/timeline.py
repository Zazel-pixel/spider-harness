"""1D Temporal checkpoints, dead-branch rewind, process/RAM cleanup, and safe rollback for 4D navigation."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import norm_rel


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _try_reap_child(pid: int) -> None:
    if pid <= 0:
        return
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    _try_reap_child(pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def terminate_process_group(pgid: int, pid: int, grace_s: float = 0.25) -> bool:
    """Safely terminate an isolated process group (`SIGTERM` then `SIGKILL`) without harming our own."""
    own_pid = os.getpid()
    own_pgrp = os.getpgrp()
    if pid == own_pid or pgid == own_pgrp:
        return False

    signaled = False
    for sig in (signal.SIGTERM, signal.SIGKILL):
        alive_before = _pid_alive(pid)
        try:
            if pgid > 0 and hasattr(os, "killpg"):
                os.killpg(pgid, sig)
                signaled = True
            elif pid > 0:
                os.kill(pid, sig)
                signaled = True
        except ProcessLookupError:
            break
        except PermissionError:
            break

        if not alive_before and sig == signal.SIGTERM:
            # Group cleanup for lingering descendants finished.
            break

        deadline = time.monotonic() + (grace_s if sig == signal.SIGTERM else 0.1)
        while time.monotonic() < deadline:
            if not _pid_alive(pid):
                break
            time.sleep(0.02)
        if not _pid_alive(pid):
            break

    _try_reap_child(pid)
    return signaled


@dataclass(slots=True)
class TemporalCheckpoint:
    """Snapshot point along the turn's 1D time axis."""

    checkpoint_id: int
    step: int
    msg_index: int
    label: str
    file_snapshots: dict[str, bytes | None] = field(default_factory=dict)
    verified: bool = False
    progress: bool = False
    verify_cmd: str = ""  # the check whose passing run anchored this point
    prey_snapshot: Any = None


@dataclass(slots=True)
class TrackedProcess:
    """Subprocess tied to the temporal checkpoint in which it was spawned."""

    pid: int
    pgid: int
    command: str
    step: int
    checkpoint_id: int
    started_at: str = field(default_factory=_utc_now)
    background: bool = False
    terminated: bool = False
    reaped_reason: str = ""
    # A kept thread: a service the task asks to leave running. It outlives the turn; a rewind of the
    # branch that started it still cuts it.
    keep: bool = False


class TimelineManager:
    """Tracks reversible file, message, and process/RAM state so discarded branches leave zero leaks."""

    def __init__(self) -> None:
        self.checkpoints: list[TemporalCheckpoint] = []
        self.rewinds_count: int = 0
        self.processes: list[TrackedProcess] = []
        self.reaped_pids: list[int] = []
        self._initial_snapshots: dict[str, bytes | None] = {}
        self.last_kept_created: list[str] = []
        self._popen_handles: dict[int, subprocess.Popen[str]] = {}

    def _norm_rel(self, rel_path: str) -> str:
        return norm_rel(rel_path)

    def current_checkpoint_id(self) -> int:
        if not self.checkpoints:
            return 0
        return self.checkpoints[-1].checkpoint_id

    def mark_initial(self, msg_index: int = 2) -> TemporalCheckpoint:
        cp = TemporalCheckpoint(
            checkpoint_id=0,
            step=0,
            msg_index=max(0, msg_index),
            label="turn-start",
            verified=False,
        )
        self.checkpoints.append(cp)
        return cp

    def capture_before_edit(
        self,
        root: Path,
        rel_path: str,
        step: int,
        msg_index: int,
    ) -> None:
        norm = self._norm_rel(rel_path)
        fp = (root.resolve() / norm).resolve()
        if norm not in self._initial_snapshots:
            # Bytes, not text: a rollback must give back the exact file (CRLF, non-UTF-8 bytes included).
            self._initial_snapshots[norm] = fp.read_bytes() if fp.is_file() else None

        current_text = fp.read_bytes() if fp.is_file() else None
        cp = TemporalCheckpoint(
            checkpoint_id=len(self.checkpoints),
            step=step,
            msg_index=max(2, msg_index),
            label=f"pre-edit:{norm}",
            file_snapshots={norm: current_text},
            verified=False,
        )
        self.checkpoints.append(cp)

    def mark_verified(
        self,
        step: int,
        msg_index: int,
        root: Path,
        files_touched: list[str],
        verify_cmd: str = "",
        prey_snapshot: Any = None,
    ) -> TemporalCheckpoint:
        snaps: dict[str, bytes | None] = {}
        root_res = root.resolve()
        for rel in files_touched:
            norm = self._norm_rel(rel)
            fp = (root_res / norm).resolve()
            if root_res in fp.parents and fp.is_file():
                snaps[norm] = fp.read_bytes()
            else:
                snaps[norm] = None
        cp = TemporalCheckpoint(
            checkpoint_id=len(self.checkpoints),
            step=step,
            msg_index=max(2, msg_index),
            label=f"verified-step-{step}",
            file_snapshots=snaps,
            verified=True,
            verify_cmd=verify_cmd,
            prey_snapshot=prey_snapshot,
        )
        self.checkpoints.append(cp)
        return cp

    def mark_progress(
        self,
        step: int,
        msg_index: int,
        root: Path,
        files_touched: list[str],
        label: str = "partial-progress",
        verify_cmd: str = "",
        prey_snapshot: Any = None,
    ) -> TemporalCheckpoint:
        """Record an unverified intermediate snapshot when a multi-failure run strictly progresses."""
        snaps: dict[str, bytes | None] = {}
        root_res = root.resolve()
        for rel in files_touched:
            norm = self._norm_rel(rel)
            fp = (root_res / norm).resolve()
            if root_res in fp.parents and fp.is_file():
                snaps[norm] = fp.read_bytes()
            else:
                snaps[norm] = None
        cp = TemporalCheckpoint(
            checkpoint_id=len(self.checkpoints),
            step=step,
            msg_index=max(2, msg_index),
            label=f"{label}-step-{step}",
            file_snapshots=snaps,
            verified=False,
            progress=True,
            verify_cmd=verify_cmd,
            prey_snapshot=prey_snapshot,
        )
        self.checkpoints.append(cp)
        return cp

    def register_process(
        self,
        pid: int,
        pgid: int,
        command: str,
        step: int,
        background: bool = False,
        popen_handle: subprocess.Popen[str] | None = None,
        keep: bool = False,
    ) -> TrackedProcess:
        rec = TrackedProcess(
            pid=pid,
            pgid=pgid,
            command=command[:180],
            step=step,
            checkpoint_id=self.current_checkpoint_id(),
            background=background,
            keep=keep,
        )
        self.processes.append(rec)
        if popen_handle is not None:
            self._popen_handles[pid] = popen_handle
        return rec

    def mark_process_exited(self, pid: int, reason: str = "exited") -> None:
        handle = self._popen_handles.pop(pid, None)
        if handle is not None:
            try:
                handle.poll()
            except Exception:
                pass
        for rec in self.processes:
            if rec.pid == pid:
                rec.terminated = True
                if not rec.reaped_reason:
                    rec.reaped_reason = reason

    def reap_processes_since(
        self,
        checkpoint_id: int,
        reason: str = "time_rewind",
        include_kept: bool = True,
    ) -> list[TrackedProcess]:
        """Terminate processes spawned at or after `checkpoint_id` (past failed branch)."""
        reaped: list[TrackedProcess] = []
        for rec in self.processes:
            if rec.terminated or rec.checkpoint_id < checkpoint_id:
                continue
            if rec.keep and not include_kept:
                continue
            terminate_process_group(rec.pgid, rec.pid)
            handle = self._popen_handles.pop(rec.pid, None)
            if handle is not None:
                try:
                    handle.wait(timeout=0.2)
                except Exception:
                    pass
                for stream in (handle.stdout, handle.stderr, handle.stdin):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass
            rec.terminated = True
            rec.reaped_reason = reason
            if rec.pid not in self.reaped_pids:
                self.reaped_pids.append(rec.pid)
            reaped.append(rec)
        return reaped

    def reap_all_remaining(self, reason: str = "turn_end") -> list[TrackedProcess]:
        """Terminate every remaining tracked process so zero processes leak in RAM.

        Kept threads are the exception: they were declared as services to leave running.
        """
        return self.reap_processes_since(0, reason=reason, include_kept=False)

    def kept_processes(self) -> list[TrackedProcess]:
        """Kept threads still running: declared with `keep`, not cut by a rewind, not exited."""
        alive: list[TrackedProcess] = []
        for rec in self.processes:
            if not rec.keep or rec.terminated:
                continue
            handle = self._popen_handles.get(rec.pid)
            if handle is not None and handle.poll() is not None:
                rec.terminated = True
                rec.reaped_reason = rec.reaped_reason or "exited"
                continue
            alive.append(rec)
        return alive

    def latest_verified_command(self) -> str:
        """The check behind the latest anchored verified point, or '' when nothing is anchored."""
        cp = self._latest_verified_checkpoint()
        return cp.verify_cmd if cp is not None else ""

    def latest_restore_prey_snapshot(self) -> Any:
        cp = self._latest_restore_checkpoint()
        return cp.prey_snapshot if cp is not None else None

    def changed_existing_files(self, root: Path) -> list[str]:
        """Files that existed when the turn began and whose content differs now (edited or deleted)."""
        root_res = root.resolve()
        changed: list[str] = []
        for norm, original in self._initial_snapshots.items():
            if original is None:
                continue
            fp = root_res / norm
            try:
                current = fp.read_bytes() if fp.is_file() else None
            except OSError:
                current = None
            if current != original:
                changed.append(norm)
        return sorted(changed)

    def has_verified_checkpoint(self) -> bool:
        return self._latest_verified_checkpoint() is not None

    def latest_restore_is_verified(self) -> bool:
        cp = self._latest_restore_checkpoint()
        return bool(cp is not None and cp.verified)

    def verified_files(self) -> list[str]:
        """Files whose content is part of the latest verified or partial-progress checkpoint."""
        cp = self._latest_restore_checkpoint()
        return sorted(cp.file_snapshots) if cp is not None else []

    def _latest_verified_checkpoint(self) -> TemporalCheckpoint | None:
        for cp in reversed(self.checkpoints):
            if cp.verified:
                return cp
        return None

    def _latest_restore_checkpoint(self) -> TemporalCheckpoint | None:
        for cp in reversed(self.checkpoints):
            if cp.verified or cp.progress:
                return cp
        return None

    def rewind_messages(
        self,
        messages: list[dict[str, Any]],
        failed_summary: str,
        pivot_prompt: str,
        restored_files: list[str] | None = None,
        kept_files: list[str] | None = None,
        plan_note: str = "",
    ) -> int:
        """Prune dead branch, reap processes from that branch, and inject preserved error."""
        verified_cp = self._latest_restore_checkpoint()
        if verified_cp is not None and verified_cp.msg_index < len(messages):
            target_cp = verified_cp
            target_idx = verified_cp.msg_index
        else:
            target_cp = self.checkpoints[0] if self.checkpoints else TemporalCheckpoint(0, 0, 2, "turn-start")
            target_idx = min(max(2, target_cp.msg_index), len(messages))

        # Never cut inside a tool-call group: keep every result of the last kept assistant call.
        while target_idx < len(messages) and messages[target_idx].get("role") == "tool":
            target_idx += 1
        reaped = self.reap_processes_since(target_cp.checkpoint_id, reason="time_rewind")
        pruned = max(0, len(messages) - target_idx)
        del messages[target_idx:]
        reap_line = (
            f"\nReaped {len(reaped)} process(es) from discarded attempt: PIDs {[p.pid for p in reaped]}."
            if reaped
            else ""
        )
        files_line = (
            f"\nFiles put back to that checkpoint (your later edits are gone): {', '.join(restored_files)}."
            if restored_files
            else ""
        )
        kept_line = (
            f"\nFiles created in the discarded attempt are still on disk, unverified: {', '.join(kept_files)}. "
            "Read them before writing them again; fix or delete what is wrong in them."
            if kept_files
            else ""
        )
        plan_line = f"\n{plan_note.strip()}" if plan_note.strip() else ""
        messages.append(
            {
                "role": "user",
                "content": (
                    f"[TIME_REWIND] Rewound {pruned} dead-branch message(s) to checkpoint "
                    f"#{target_cp.checkpoint_id} ({target_cp.label}).{reap_line}{files_line}{kept_line}{plan_line}\n"
                    f"Preserved error from failed branch: {failed_summary}\n"
                    f"{pivot_prompt.strip()}"
                ),
            }
        )
        self.rewinds_count += 1
        return pruned

    def rollback_files(
        self, root: Path, to_verified: bool = True, reap: bool = True, keep_created: bool = False
    ) -> list[str]:
        """Restore workspace files and reap processes spawned after the target checkpoint."""
        self.last_kept_created = []
        root_res = root.resolve()
        target_snaps: dict[str, bytes | None] = {}
        target_cp_id = 0
        if to_verified:
            verified_cp = self._latest_restore_checkpoint()
            if verified_cp is not None and verified_cp.file_snapshots:
                # Files first touched AFTER the verified checkpoint go back to their initial content.
                target_snaps = {**self._initial_snapshots, **verified_cp.file_snapshots}
                target_cp_id = verified_cp.checkpoint_id
        if not target_snaps:
            target_snaps = dict(self._initial_snapshots)
            target_cp_id = 0

        if reap:
            self.reap_processes_since(target_cp_id, reason="rollback")

        restored: list[str] = []
        for norm in sorted(target_snaps.keys()):
            fp = (root_res / norm).resolve()
            if root_res not in fp.parents:
                continue
            saved = target_snaps[norm]
            if saved is None:
                if fp.exists() and fp.is_file():
                    if keep_created:
                        self.last_kept_created.append(norm)
                        continue
                    fp.unlink()
                    restored.append(norm)
            else:
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(saved)
                restored.append(norm)
        return restored
