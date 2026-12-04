"""Verify and load local holdout fixtures without executing their scripts."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from itertools import islice
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat


_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,79}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_CATEGORIES = {"code", "enterprise", "enterprise-xlsx"}
_FORBIDDEN = {"solutions", "oracles", "check.py", "verify_suite.py",
              "apply_reference.py", "apply_partial.py"}
_MAX_CASES = 32
_MAX_FILES = 128
_MAX_ENTRIES = 512
_MAX_DEPTH = 12
_MAX_MANIFEST_BYTES = 128 * 1024
_MAX_FILE_BYTES = 8 * 1024 * 1024
_MAX_WORKSPACE_BYTES = 24 * 1024 * 1024
_MAX_SUITE_BYTES = 64 * 1024 * 1024
_MAX_PROMPT_BYTES = 1500
_MAX_ORACLE_BYTES = 64 * 1024
_OPEN_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_OPEN_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


@dataclass(frozen=True)
class HoldoutCase:
    slug: str
    category: str
    task: str
    files: dict[str, bytes]
    _oracle_code: str

    def sources(self):
        return self.files.copy()

    def oracle(self):
        return self._oracle_code


@contextmanager
def _directory(parts, parent=None):
    descriptor = os.open("/", _OPEN_DIRECTORY) if parent is None else os.dup(parent)
    try:
        for part in parts:
            next_descriptor = os.open(part, _OPEN_DIRECTORY, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_descriptor
        yield descriptor
    finally:
        os.close(descriptor)


def _stamp(info):
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_file(parent, name, limit):
    with os.fdopen(os.open(name, _OPEN_FILE, dir_fd=parent), "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError(f"Holdout inputs must be regular files without links: {name}")
        if before.st_size > limit:
            raise ValueError(f"Holdout input exceeds its byte budget: {name}")
        data = stream.read(limit + 1)
        if len(data) != before.st_size or _stamp(os.fstat(stream.fileno())) != _stamp(before):
            raise ValueError(f"Holdout input changed while being read: {name}")
        return data


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate key in holdout manifest: {key}")
        result[key] = value
    return result


def _workspace_path(name):
    if not isinstance(name, str) or not name or len(name.encode("utf-8")) > 400:
        raise ValueError("Invalid holdout workspace path")
    path = PurePosixPath(name)
    if (path.is_absolute() or path.as_posix() != name or not path.parts or len(path.parts) > _MAX_DEPTH
            or any(part in {"", ".", ".."} or part.casefold() in _FORBIDDEN for part in path.parts)
            or any(ord(char) < 32 or char == "\\" for char in name)):
        raise ValueError(f"Invalid holdout workspace path: {name!r}")


_PROJET = str(Path(__file__).resolve().parents[2])


def _sans_jeton(value):
    """Published manifests write {projet} instead of the repository path."""
    if isinstance(value, str):
        return value.replace("{projet}", _PROJET)
    if isinstance(value, list):
        return [_sans_jeton(item) for item in value]
    if isinstance(value, dict):
        return {key: _sans_jeton(item) for key, item in value.items()}
    return value


def _manifest(root, raw):
    data = _sans_jeton(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object))
    if not isinstance(data, dict) or data.get("suite_root") != str(root):
        raise ValueError("Holdout manifest suite_root must name its canonical directory")
    if "rubric_path" in data and data["rubric_path"] != str(root / "RUBRIC.md"):
        raise ValueError("Invalid holdout rubric path")
    entries = data.get("tasks")
    if not isinstance(entries, list) or not 1 <= len(entries) <= _MAX_CASES:
        raise ValueError("Holdout manifest must declare between 1 and 32 tasks")
    cases = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Expected a holdout task object")
        slug = entry.get("slug")
        if not isinstance(slug, str) or not _SLUG.fullmatch(slug) or slug in cases:
            raise ValueError(f"Invalid or duplicate holdout task slug: {slug!r}")
        category = entry.get("category")
        if not isinstance(category, str) or category not in _CATEGORIES:
            raise ValueError(f"Unsupported holdout task category for {slug}")
        declared = {
            "prompt_path": root / "tasks" / slug / "prompt.txt",
            "workspace_path": root / "tasks" / slug / "workspace",
            "oracle_path": root / "oracles" / slug / "check.py",
        }
        for field, expected in declared.items():
            if entry.get(field) != str(expected):
                raise ValueError(f"{slug} has a noncanonical {field}")
        seals = {}
        for field in ("prompt_sha256", "oracle_sha256"):
            if field in entry:
                digest = entry[field]
                if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
                    raise ValueError(f"{slug} has an invalid {field}")
                seals[field] = digest
        hashes = entry.get("workspace_sha256")
        if not isinstance(hashes, dict) or not 1 <= len(hashes) <= _MAX_FILES:
            raise ValueError(f"{slug} must list between 1 and 128 workspace files")
        for path, digest in hashes.items():
            _workspace_path(path)
            if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
                raise ValueError(f"Invalid SHA-256 for {slug}/{path}")
        cases[slug] = (category, hashes, seals)
    return cases


def _selection(cases, names):
    if names is None:
        return tuple(cases)
    if isinstance(names, str):
        names = [names]
    else:
        try:
            names = list(islice(names, _MAX_CASES + 1))
        except TypeError as error:
            raise ValueError("Supply one or more holdout task names") from error
    if not 1 <= len(names) <= _MAX_CASES or any(not isinstance(name, str) or name not in cases for name in names):
        raise ValueError("Unknown or empty holdout task selection")
    if len(set(names)) != len(names):
        raise ValueError("Holdout task names must be distinct")
    return names


def _workspace(parent, hashes, remaining):
    files = {}
    entries = 0
    remaining = min(remaining, _MAX_WORKSPACE_BYTES)

    def walk(directory, relative):
        nonlocal entries, remaining
        with os.scandir(directory) as scanner:
            for entry in scanner:
                entries += 1
                if entries > _MAX_ENTRIES:
                    raise ValueError("Holdout workspace has too many filesystem entries")
                name = f"{relative}/{entry.name}" if relative else entry.name
                _workspace_path(name)
                if entry.is_dir(follow_symlinks=False):
                    with _directory((entry.name,), directory) as child:
                        walk(child, name)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    raise ValueError(f"Nonregular holdout workspace entry: {name}")
                if name not in hashes or name in files:
                    raise ValueError(f"Unmanifested or duplicate holdout workspace file: {name}")
                data = _read_file(directory, entry.name, min(remaining, _MAX_FILE_BYTES))
                if sha256(data).hexdigest() != hashes[name]:
                    raise ValueError(f"Holdout SHA-256 mismatch: {name}")
                files[name] = data
                remaining -= len(data)

    with _directory(("workspace",), parent) as source:
        walk(source, "")
    if files.keys() != hashes.keys():
        raise ValueError(f"Missing holdout workspace files: {', '.join(sorted(hashes.keys() - files.keys()))}")
    return dict(sorted(files.items()))


def load_suite(root, names=None):
    """Load selected tasks from a canonical local suite; never load solution scripts."""
    root = Path(root).expanduser().absolute()
    if root == Path("/") or ".." in root.parts:
        raise ValueError("Select a canonical local holdout suite directory")
    output = []
    remaining = _MAX_SUITE_BYTES
    try:
        with _directory(root.parts[1:]) as suite:
            manifest = _manifest(root, _read_file(suite, "manifest.json", _MAX_MANIFEST_BYTES))
            for slug in _selection(manifest, names):
                category, hashes, seals = manifest[slug]
                with _directory(("tasks", slug), suite) as task_dir:
                    prompt_data = _read_file(task_dir, "prompt.txt", _MAX_PROMPT_BYTES)
                    if "prompt_sha256" in seals and sha256(prompt_data).hexdigest() != seals["prompt_sha256"]:
                        raise ValueError(f"Holdout prompt SHA-256 mismatch: {slug}")
                    prompt = prompt_data.decode("utf-8")
                    if not prompt.strip():
                        raise ValueError(f"Empty holdout task prompt: {slug}")
                    files = _workspace(task_dir, hashes, remaining)
                remaining -= sum(len(value) for value in files.values())
                with _directory(("oracles", slug), suite) as oracle_dir:
                    oracle = _read_file(oracle_dir, "check.py", _MAX_ORACLE_BYTES)
                if not oracle.strip():
                    raise ValueError(f"Empty holdout oracle: {slug}")
                if "oracle_sha256" in seals and sha256(oracle).hexdigest() != seals["oracle_sha256"]:
                    raise ValueError(f"Holdout oracle SHA-256 mismatch: {slug}")
                try:
                    compile(oracle, f"oracles/{slug}/check.py", "exec", dont_inherit=True)
                except SyntaxError as error:
                    raise ValueError(f"Invalid Python in holdout oracle: {slug}") from error
                output.append(HoldoutCase(slug, category, prompt, files, oracle.decode("utf-8")))
    except OSError as error:
        raise ValueError(f"Cannot read holdout suite safely: {error}") from error
    return tuple(output)
