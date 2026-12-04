"""Classify two public pagination examples in memory and report observed source windows."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys


ROOT = Path.cwd()
sys.path.insert(0, str(ROOT))
COMMON = ("archive_registry/feed.py", "page")
SNAPSHOT = ("archive_registry/storage.py", "Storage.current_sequence")
CONTINUATION = ("archive_registry/cursors.py", "consume")
BOUNDARY = ("archive_registry/storage.py", "Storage.select")
CASES = {
    "snapshot_cutoff": ("backfill_entered", (COMMON, SNAPSHOT, CONTINUATION)),
    "timestamp_ties": ("ties_skipped", (BOUNDARY, COMMON, CONTINUATION)),
}


def ids(reply):
    return [row["archive_id"] for row in reply["records"]]


def exercise(label, registry):
    if label == "snapshot_cutoff":
        registry.add("arc-bundle", "annex", "film", "2022-10-12T16:30:00Z", "Bundle intake")
        registry.add("arc-index", "annex", "film", "2022-10-12T12:30:00Z", "Original index")
        top = registry.page(collection="annex", limit=1)
        if ids(top) != ["arc-bundle"] or not top["next_cursor"]:
            raise ValueError("unexpected control page")
        registry.add("arc-fill", "annex", "film", "2022-10-12T15:00:00Z", "Added later")
        continuation = registry.page(collection="annex", cursor=top["next_cursor"])
        observed = ids(continuation)
        if continuation["next_cursor"] is not None:
            raise ValueError("unexpected continuation")
        return observed, ["arc-index"], ["arc-fill", "arc-index"]

    for suffix in ("44", "45", "42"):
        registry.add("arc-" + suffix, "paper", "audio", "2022-10-12T12:45:00Z", suffix)
    registry.add("arc-deep", "paper", "audio", "2022-10-12T12:00:00Z", "Previous hour")
    top = registry.page(kind="audio", limit=1)
    if ids(top) != ["arc-45"] or not top["next_cursor"]:
        raise ValueError("unexpected tie control page")
    continuation = registry.page(kind="audio", cursor=top["next_cursor"])
    if continuation["next_cursor"] is not None:
        raise ValueError("unexpected tie continuation")
    return ids(continuation), ["arc-44", "arc-42", "arc-deep"], ["arc-deep"]


def observe(label):
    watched = CASES[label][1]
    frames = {}

    def visit(frame, event, _result):
        if event != "call":
            return
        code = frame.f_code
        path = Path(code.co_filename)
        if path.is_relative_to(ROOT):
            key = path.relative_to(ROOT).as_posix(), code.co_qualname
            if key in watched:
                frames[key] = code.co_firstlineno

    from archive_registry import Registry

    with Registry(":memory:") as registry:
        previous = sys.getprofile()
        sys.setprofile(visit)
        try:
            actual, expected, regression = exercise(label, registry)
        finally:
            sys.setprofile(previous)
    if actual not in (expected, regression):
        raise ValueError("different regression")
    reads = [{"path": key[0], "start": frames[key]} for key in watched if key in frames]
    if not reads:
        raise ValueError("no observed source")
    return actual == expected, reads


def main(args):
    with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
        if args == ["--check"]:
            for label in CASES:
                if not observe(label)[0]:
                    raise AssertionError(label)
            return 0
        if len(args) != 1 or args[0] not in CASES:
            return 1
        label = args[0]
        try:
            correct, reads = observe(label)
        except (ImportError, ValueError, TypeError, KeyError, OSError):
            return 1
    if correct:
        return 1
    print(json.dumps({"control": "accepted", "variant": CASES[label][0], "reads": reads}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
