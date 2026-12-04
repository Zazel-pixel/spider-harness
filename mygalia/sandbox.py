"""Run workspace code in a networkless Linux mount and PID namespace."""

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import tempfile

from .workspace import sensitive, test_path


_METADATA_DIRS = {".git", ".spider", ".hg", ".svn"}
_SYSTEM_PATHS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/dev", "/proc")
_MAX_PROTECTION_ENTRIES = 100_000
_MAX_PROTECTION_DEPTH = 64
_MAX_PROTECTION_ARGUMENT_BYTES = 96_000


def _identity(status):
    return status.st_dev, status.st_ino


def _workspace_protection(root, *, protect_tests=False):
    """Plan masks from filesystem metadata without opening workspace files."""
    entries = 0
    metadata = []
    files = {}
    protected = set()
    read_only_tests = set()
    try:
        root_identity = _identity(root.stat())
        directories = [(root_identity, Path("."))]
        pending = [(Path("."), False, False, root_identity)]
        while pending:
            parent, covered, readonly_metadata, parent_identity = pending.pop()
            with os.scandir(root / parent) as children:
                for entry in children:
                    entries += 1
                    relative = parent / entry.name
                    if entries > _MAX_PROTECTION_ENTRIES or len(relative.parts) > _MAX_PROTECTION_DEPTH:
                        raise RuntimeError("Sandbox refused: workspace protection scan exceeds its limits")
                    managed = parent == Path(".") and entry.name in _METADATA_DIRS
                    hidden = covered or (not managed and sensitive(entry.name))
                    readonly = readonly_metadata or managed
                    status = entry.stat(follow_symlinks=False)
                    identity = _identity(status)
                    if stat.S_ISDIR(status.st_mode):
                        directories.append((identity, relative))
                        pending.append((relative, hidden, readonly, identity))
                    elif stat.S_ISREG(status.st_mode):
                        files.setdefault(identity, []).append(
                            (relative, status.st_nlink, (parent_identity, entry.name), readonly),
                        )
                        if protect_tests and not hidden and test_path(relative):
                            read_only_tests.add(identity)
                    elif not covered and (hidden or managed):
                        raise RuntimeError("Sandbox refused: cannot mask a sensitive symlink or special file")
                    else:
                        continue
                    if hidden:
                        protected.add(identity)
                    if managed:
                        metadata.append(relative)
    except OSError as error:
        raise RuntimeError("Sandbox refused: cannot inspect workspace protection metadata") from error

    leaves = []
    for identity, names in files.items():
        known_links = len({entry for _, _, entry, _ in names})
        needs_proven_aliases = identity in protected or not all(readonly for _, _, _, readonly in names)
        if needs_proven_aliases and any(links > known_links for _, links, _, _ in names):
            raise RuntimeError("Sandbox refused: a workspace file has an unverified hard-link alias")
        if identity in protected:
            leaves.extend(relative for relative, _, _, _ in names)
        elif identity in read_only_tests:
            metadata.extend(relative for relative, _, _, readonly in names if not readonly)
    folders = {relative for identity, relative in directories if identity in protected}
    if Path(".") in folders:
        raise RuntimeError("Sandbox refused: the workspace root aliases a sensitive directory")
    masks = []
    for relative in sorted(folders | set(leaves)):
        if any(parent in folders for parent in relative.parents):
            continue
        target = f"/work/{relative.as_posix()}"
        if relative in folders:
            masks.extend(("--tmpfs", target, "--remount-ro", target))
        else:
            masks.extend(("--ro-bind", "/dev/null", target))
    mask_bytes = sum(len(os.fsencode(arg)) + 1 for arg in masks)
    bind_bytes = sum(len(os.fsencode(root / path)) + len(os.fsencode(f"/work/{path}")) + 12 for path in metadata)
    if mask_bytes + bind_bytes > _MAX_PROTECTION_ARGUMENT_BYTES:
        raise RuntimeError("Sandbox refused: protected workspace mounts exceed the command budget")
    aliases = protected | read_only_tests | {identity for identity, _ in directories}
    return sorted(metadata), masks, aliases


def _overlap(first, second):
    return first.is_relative_to(second) or second.is_relative_to(first)


def _safe_mounts(root, mounts, protected_aliases):
    mounted = []
    remaining = _MAX_PROTECTION_ENTRIES
    for source, target in mounts:
        destination = PurePosixPath(target)
        if destination.anchor != "/" or ".." in destination.parts or _overlap(destination, PurePosixPath("/work")):
            raise RuntimeError("Sandbox refused: supplemental mounts cannot alter the workspace mount")
        try:
            source = Path(source).resolve(strict=True)
            status = source.stat()
            if _overlap(root, source) or _identity(status) in protected_aliases:
                raise RuntimeError("Sandbox refused: a supplemental mount would expose another workspace view")
            pending = [source] if stat.S_ISDIR(status.st_mode) else []
            while pending:
                with os.scandir(pending.pop()) as children:
                    for entry in children:
                        remaining -= 1
                        if remaining < 0:
                            raise RuntimeError("Sandbox refused: supplemental mount inspection exceeds its limits")
                        child = entry.stat(follow_symlinks=False)
                        if _identity(child) in protected_aliases:
                            raise RuntimeError("Sandbox refused: a supplemental mount would expose another workspace view")
                        if stat.S_ISDIR(child.st_mode):
                            pending.append(entry.path)
        except OSError as error:
            raise RuntimeError("Sandbox refused: cannot inspect a supplemental mount") from error
        mounted.extend(("--ro-bind", str(source), target))
    return mounted


@dataclass(frozen=True)
class CommandResult:
    code: int
    output: str
    timed_out: bool = False


class Sandbox:
    def __init__(self) -> None:
        self.executable = shutil.which("bwrap")
        if not self.executable:
            raise RuntimeError("Bubblewrap (bwrap) is required")

    def command(self, root: Path, argv: list[str], *, write: bool,
                mounts: tuple[tuple[Path, str], ...] = (), protect_tests: bool = False) -> list[str]:
        root = root.resolve()
        if any(_overlap(root, Path(path).resolve()) for path in _SYSTEM_PATHS):
            raise RuntimeError("Sandbox refused: the workspace overlaps a system mount")
        metadata, masks, protected_aliases = _workspace_protection(root, protect_tests=write and protect_tests)
        supplemental = _safe_mounts(root, mounts, protected_aliases)
        command = [
            self.executable, "--die-with-parent", "--unshare-pid", "--unshare-net",
            "--unshare-ipc", "--unshare-uts", "--new-session", "--clearenv",
            "--ro-bind", "/usr", "/usr", "--proc", "/proc", "--dev", "/dev",
            "--tmpfs", "/tmp", "--dir", "/home/gamma",
            "--setenv", "HOME", "/home/gamma", "--setenv", "PATH", "/usr/bin:/bin",
            "--setenv", "LANG", "C.UTF-8", "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--bind" if write else "--ro-bind", str(root), "/work",
        ]
        for path in ("/bin", "/sbin", "/lib", "/lib64"):
            link = Path(path)
            if link.is_symlink():
                command += ["--symlink", str(link.readlink()), path]
            elif link.exists():
                command += ["--ro-bind", path, path]
        for path in metadata:
            command += ["--ro-bind", str(root / path), f"/work/{path}"]
        return [*command, *supplemental, *masks, "--chdir", "/work", "--", *argv]

    def run(self, root: Path, argv: list[str], *, write: bool = False,
            mounts: tuple[tuple[Path, str], ...] = (), timeout: float = 30,
            input_text: str | None = None, limit: int = 4500, protect_tests: bool = False) -> CommandResult:
        command = self.command(root, argv, write=write, mounts=mounts, protect_tests=protect_tests)
        with tempfile.TemporaryFile() as output:
            timed_out = False
            try:
                process = subprocess.run(
                    command, input=(input_text or "").encode(), stdout=output,
                    stderr=subprocess.STDOUT, timeout=timeout, env={}, check=False,
                )
                code = process.returncode
            except subprocess.TimeoutExpired:
                code = 124
                timed_out = True
            size = output.tell()
            output.seek(max(0, size - limit))
            body = output.read().decode("utf-8", errors="replace")
        prefix = "[output truncated]\n" if size > limit else ""
        if timed_out:
            prefix = "Command timed out\n" + prefix
        return CommandResult(code, prefix + body, timed_out=timed_out)

    def check(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gamma-probe-") as directory:
            probe = self.run(Path(directory), ["/usr/bin/true"], timeout=8)
        if probe.code:
            raise RuntimeError(f"Bubblewrap isolation unavailable: {probe.output.strip()}")
