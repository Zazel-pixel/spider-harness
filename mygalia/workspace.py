"""Bounded code observations and exact, repository-scoped edits."""

from contextlib import contextmanager
import fcntl
import fnmatch
import hashlib
from itertools import islice
import os
from pathlib import Path
import re
import stat
import tempfile

IGNORED = {".git", ".hg", ".svn", ".spider", ".ssh", ".aws", ".gnupg", ".kube",
           "__pycache__", "node_modules", ".venv", "venv", ".pytest_cache", "dist", "build"}
SENSITIVE = (".env", ".env.*", "*.pem", "*.key", "*.p12", "id_rsa*", "id_ed25519*",
             ".npmrc", ".netrc", "*credentials*", "*secret*", "*.kdbx", "*.tfstate", "*.tfvars")
TOKEN = re.compile(
    r"(?i)(?:\b(?:sk[-_](?:ant-|proj-)?|gh[pousr]_|github_pat_|AIza)[A-Za-z0-9_-]{16,}"
    r"|\bBearer\s+[A-Za-z0-9._-]{16,}"
    r"|-----BEGIN [^-]+PRIVATE KEY-----[\s\S]*?-----END [^-]+PRIVATE KEY-----"
    r"|(?:password|api[_-]?key|secret|access[_-]?token)\s*[:=]\s*['\"][^'\"\n]{4,}['\"])"
)
MAX_FILE_BYTES = 2_000_000
MAX_EDIT_BYTES = 8000
WORKSPACE_FILE_LIMIT = 20_000
MISSING_READ_WITH_MATCHES = "File not found at this path. Matching project files:"
_SOURCE_LINE_END = re.compile(r"\r\n|[\r\n]")


def compact(text, max_bytes):
    raw = str(text).encode("utf-8", errors="replace")
    if len(raw) > max_bytes:
        return raw[:max(0, max_bytes - 4)].decode("utf-8", errors="ignore") + " ..."
    return raw.decode("utf-8")


def redact(text, root):
    return TOKEN.sub("[redacted]", str(text).replace(str(root) + "/", ""))


def source_lines(text, *, keepends=False):
    """Split physical source lines on CRLF, LF, and CR only."""
    lines = []
    start = 0
    for ending in _SOURCE_LINE_END.finditer(text):
        stop = ending.end() if keepends else ending.start()
        lines.append(text[start:stop])
        start = ending.end()
    if start < len(text):
        lines.append(text[start:])
    return lines


def sensitive(path):
    parts = Path(path).parts
    return any(part in IGNORED or any(fnmatch.fnmatch(part.lower(), p) for p in SENSITIVE)
               for part in parts)


def test_path(path):
    name = Path(path).name
    return (any(part in {"test", "tests", "__tests__", "spec", "specs"} for part in Path(path).parts[:-1])
            or name.startswith("test_") or name.endswith(("_test.py", "_test.go"))
            or ".test." in name or ".spec." in name)


def resolve_root(raw):
    root = Path(raw).expanduser().resolve()
    home = Path.home().resolve()
    if not root.is_dir() or root in {*home.parents, home, home / "Projets", Path("/tmp")}:
        raise ValueError("Select a single project directory")
    return root


@contextmanager
def project_lock(root):
    lockdir = Path(tempfile.gettempdir()) / f"mygalia-{os.getuid()}"
    lockdir.mkdir(mode=0o700, exist_ok=True)
    if lockdir.is_symlink() or lockdir.stat().st_uid != os.getuid() or lockdir.stat().st_mode & 0o077:
        raise RuntimeError("Cannot use the project lock directory safely")
    lockid = hashlib.sha256(os.fsencode(root)).hexdigest()
    with (lockdir / lockid).open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"Migalia Gamma already works in {root}") from error
        yield


def files(root, *, max_files=WORKSPACE_FILE_LIMIT):
    count = 0
    for folder, dirs, names in os.walk(root, followlinks=False):
        directory = Path(folder)
        dirs[:] = [name for name in sorted(dirs) if not sensitive(name)]
        for name in sorted(names):
            if sensitive(name):
                continue
            path = directory / name
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISREG(mode):
                yield path
                count += 1
                if count >= max_files:
                    return


def _edit_image(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (FileNotFoundError, NotADirectoryError):
        raise ValueError("File must be a regular text file under 2 MB") from None
    with os.fdopen(descriptor, "rb") as handle:
        status = os.fstat(handle.fileno())
        if not stat.S_ISREG(status.st_mode) or status.st_size > MAX_FILE_BYTES:
            raise ValueError("File must be a regular text file under 2 MB")
        data = handle.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("File must be a regular text file under 2 MB")
    return data, (status.st_dev, status.st_ino, stat.S_IMODE(status.st_mode))


def _replace_edit_image(path, before, identity, after):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(after)
        temporary.chmod(identity[2])
        try:
            unchanged = path.resolve() == path and _edit_image(path) == (before, identity)
        except (OSError, ValueError):
            unchanged = False
        if not unchanged:
            raise RuntimeError("File changed during the proposed edit")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _preserve_python_syntax(path, before, after):
    if path.suffix != ".py":
        return
    try:
        compile(before, path.name, "exec", dont_inherit=True)
    except SyntaxError:
        return
    try:
        compile(after, path.name, "exec", dont_inherit=True)
    except SyntaxError as error:
        raise ValueError(f"Python syntax check rejected line {error.lineno}: {error.msg}") from None


def _line_ending(line):
    if line.endswith("\r\n"):
        return "\r\n"
    return line[-1:] if line.endswith(("\r", "\n")) else ""


class Workspace:
    def __init__(self, root, *, test_edits=False):
        self.root = root
        self.test_edits = test_edits
        self.preserve_python_syntax = False

    def snapshot(self):
        manifest = {}
        for path in files(self.root):
            with path.open("rb") as source:
                status = os.fstat(source.fileno())
                if status.st_size <= MAX_FILE_BYTES or test_path(path.relative_to(self.root)):
                    digest = hashlib.file_digest(source, "sha256").hexdigest()
                else:
                    digest = f"size:{status.st_size};mtime:{status.st_mtime_ns}"
            manifest[path.relative_to(self.root).as_posix()] = digest
        return manifest

    def path(self, raw):
        if not isinstance(raw, str) or not raw or len(raw) > 400:
            raise ValueError("Supply a project-relative file path")
        path = Path(raw)
        if path.is_absolute() or ".." in path.parts or sensitive(path):
            raise ValueError("Path must be a non-sensitive path within the project")
        local = self.root / path
        if local.resolve() != local or local == self.root:
            raise ValueError("Symlinks and project-root targets are unavailable")
        return local

    def read(self, raw, start=None, *, match=None, byte_limit=480):
        path = self.path(raw)
        try:
            status = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            candidates = [candidate.relative_to(self.root).as_posix()
                          for candidate in islice((entry for entry in files(self.root) if entry.name == path.name), 3)]
            if candidates:
                raise ValueError(MISSING_READ_WITH_MATCHES + "\n" + "\n".join(candidates)) from None
            raise ValueError("File not found at this path") from None
        if not stat.S_ISREG(status.st_mode) or status.st_size > MAX_FILE_BYTES:
            raise ValueError("File must be a regular text file under 2 MB")
        lines = source_lines(path.read_text(encoding="utf-8"))
        if match is not None:
            if start is not None:
                raise ValueError("Use either start or match for a file read")
            needle = self._literal(match)
            start = next((index for index, line in enumerate(lines, 1) if needle in line.casefold()), None)
            if start is None:
                return f"No literal match in {len(lines)} lines"
        else:
            start = max(1, int(start)) if start is not None else 1
        if start > len(lines):
            return f"End of file ({len(lines)} lines)"
        excerpt = []
        size = 0
        abbreviated = False
        for index in range(start, min(len(lines) + 1, start + 75)):
            line = f"{index}: {lines[index - 1]}"
            line_size = len(line.encode()) + 1
            if size + line_size > byte_limit:
                if not excerpt:
                    excerpt.append(compact(line, byte_limit - 1))
                    abbreviated = True
                break
            excerpt.append(line)
            size += line_size
        end = start + len(excerpt) - 1
        header = f"Lines {start}-{end} of {len(lines)}."
        if end < len(lines):
            header += f" Next start: {end + 1}."
        if abbreviated:
            header += " Long line abbreviated."
        return "\n".join([header, *excerpt])

    @staticmethod
    def _literal(query):
        if not isinstance(query, str) or not query.strip() or len(query) > 160:
            raise ValueError("Search requires short literal text")
        return query.casefold()

    def search(self, query):
        needle = self._literal(query)
        matches = []
        for path in files(self.root, max_files=6000):
            name = path.relative_to(self.root).as_posix()
            try:
                if path.stat().st_size > 200_000:
                    continue
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            for index, line in enumerate(source_lines(text), start=1):
                if needle in line.casefold():
                    matches.append(f"{name}:{index}: {compact(line.strip(), 160)}")
                    if len(matches) == 12:
                        return "\n".join(matches)
        return "\n".join(matches) or "No matches"

    def edit(self, raw, old, new, *, create=False):
        path = self.path(raw)
        if not self.test_edits and test_path(raw) and not create:
            raise ValueError("Changing an existing test requires --allow-test-edits")
        if not isinstance(new, str) or len(new.encode()) > MAX_EDIT_BYTES:
            raise ValueError("Replacement text is limited to 8,000 UTF-8 bytes")
        if create:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as handle:
                handle.write(new)
            return "Created"
        if not isinstance(old, str) or not old or len(old) > MAX_EDIT_BYTES:
            raise ValueError("Provide non-empty exact text to replace")
        before, identity = _edit_image(path)
        old_bytes, new_bytes = old.encode(), new.encode()
        if b"\r\n" in before:
            old_bytes = old_bytes.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            new_bytes = new_bytes.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        if old_bytes == new_bytes:
            raise ValueError("The replacement must differ from the original text")
        position = before.find(old_bytes)
        if position == -1:
            raise ValueError("No exact source match. Copy current text with indentation and without line numbers.")
        if before.find(old_bytes, position + 1) != -1:
            raise ValueError("The source matches more than once. Include surrounding text to identify one occurrence.")
        updated = before.replace(old_bytes, new_bytes, 1)
        if self.preserve_python_syntax:
            _preserve_python_syntax(path, before, updated)
        _replace_edit_image(path, before, identity, updated)
        return "Edited"

    def edit_lines(self, raw, start, end, new, *, expected_digest, journal=None):
        """Replace inclusive, 1-based lines without copying their final separator.

        A final separator in new is optional. An empty replacement deletes the
        range, including its separators.
        """
        path = self.path(raw)
        if not self.test_edits and test_path(raw):
            raise ValueError("Changing an existing test requires --allow-test-edits")
        if type(start) is not int or type(end) is not int or not 1 <= start <= end:
            raise ValueError("Provide a non-empty range of positive integer lines")
        if not isinstance(expected_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_digest):
            raise ValueError("Provide the SHA-256 digest of the complete source file")
        if not isinstance(new, str) or len(new.encode()) > MAX_EDIT_BYTES:
            raise ValueError("Replacement text is limited to 8,000 UTF-8 bytes")
        before, identity = _edit_image(path)
        if hashlib.sha256(before).hexdigest() != expected_digest:
            raise ValueError("The source revision changed since inspection")
        lines = source_lines(before.decode("utf-8"), keepends=True)
        if end > len(lines):
            raise ValueError("Line range exceeds the current source")
        selected = "".join(lines[start - 1:end]).encode()
        if len(selected) > MAX_EDIT_BYTES:
            raise ValueError("Selected source is limited to 8,000 UTF-8 bytes")
        replacement = b""
        if new:
            ending = _line_ending(lines[end - 1])
            separator = ending or (_line_ending(lines[end - 2]) if end > 1 else "\n")
            body = separator.join(source_lines(new)).encode()
            if len(body) > MAX_EDIT_BYTES:
                raise ValueError("Replacement text is limited to 8,000 UTF-8 bytes")
            replacement = body + ending.encode()
        if selected == replacement:
            raise ValueError("The replacement must differ from the original text")
        offset = len("".join(lines[:start - 1]).encode())
        updated = before[:offset] + replacement + before[offset + len(selected):]
        if self.preserve_python_syntax:
            _preserve_python_syntax(path, before, updated)
        _replace_edit_image(path, before, identity, updated)
        if journal is not None:
            journal[raw] = before, hashlib.sha256(updated).hexdigest()
        return "Edited"

    def restore_line_edits(self, journal):
        """Restore edits only while every recorded replacement is still current."""
        replacements = []
        for raw, (original, edited_digest) in journal.items():
            path = self.path(raw)
            current, identity = _edit_image(path)
            if hashlib.sha256(current).hexdigest() != edited_digest:
                raise RuntimeError("A probe source changed before its edit could be restored")
            replacements.append((path, current, identity, original))
        for path, current, identity, original in replacements:
            _replace_edit_image(path, current, identity, original)
