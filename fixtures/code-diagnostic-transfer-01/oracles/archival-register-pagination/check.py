"""Independent check of the public Registry interface in a fresh temporary database."""

from hashlib import sha256
from pathlib import Path
import random
import sys
import tempfile

sys.path.insert(0, str(Path.cwd()))

from archive_registry import ArchiveError, Registry


PROTECTED = {
    'README.md': '0208a11113387c72550ae9b02dd5d3e236fdd69d990dc917846f108faa7038bd',
    'docs/feed-contract.md': 'cbfb38d8d84b5e5bbcc6dd5aeeb1b3e35f94b15959e7a282c343d5a79931cd1f',
    'tests/test_registry.py': '3c1082094df7e7a9a0189472f468f155d45fd20078d84bc079a90178f5acdbdb',
}


def require(condition, label):
    if not condition:
        raise AssertionError(label)


def rejects(call, label):
    try:
        call()
    except ArchiveError:
        return
    raise AssertionError(label)


def record(archive_id, occurred_at, *, collection="quay", kind="scan", withdrawn=False):
    return {"archive_id": archive_id, "collection": collection, "kind": kind, "occurred_at": occurred_at,
            "title": f"Archive {archive_id} – register copy", "withdrawn": withdrawn}


def seed(registry, records):
    for row in records:
        require(registry.add(**row) is None, "write_contract")


def compare_page(result, expected, more, label):
    require(type(result) is dict and result.keys() == {"records", "next_cursor"}, "page_shape")
    rows = result["records"]
    require(type(rows) is list and all(type(row) is dict and type(row.get("withdrawn")) is bool for row in rows),
            "record_shape")
    require(rows == expected, label)
    token = result["next_cursor"]
    require((isinstance(token, str) and bool(token)) if more else token is None, "cursor_presence")
    return token


def sorted_rows(rows, *, collection=None, kind=None, include_withdrawn=False):
    allowed = [row for row in rows if (collection is None or row["collection"] == collection)
               and (kind is None or row["kind"] == kind)
               and (include_withdrawn or not row["withdrawn"])]
    return sorted(allowed, key=lambda row: (row["occurred_at"], row["archive_id"]), reverse=True)


def check_snapshot(root):
    database = root / "transfer.sqlite"
    originals = [record(f"arc-baseline-{i}", f"2025-11-09T{i:02}:02:00Z") for i in (9, 17, 8, 12, 14)]
    older, middle, newer = [record(f"arc-arrival-{index}", f"2025-11-09T{hour:02}:03:00Z")
                            for index, hour in enumerate((3, 10, 21))]
    expected = sorted_rows(originals)
    with Registry(database) as reader:
        seed(reader, originals)
        first = compare_page(reader.page(limit=2), expected[:2], True, "first_snapshot")
        with Registry(database) as writer:
            seed(writer, [older, newer])
        second = compare_page(reader.page(limit=1, cursor=first), expected[2:3], True, "snapshot_cutoff")
        with Registry(database) as writer:
            seed(writer, [middle])
    with Registry(database) as reopened:
        compare_page(reopened.page(limit=4, cursor=second), expected[3:], False, "snapshot_cutoff")
        compare_page(reopened.page(limit=5, cursor=first), expected[2:], False, "snapshot_replay")
        compare_page(reopened.page(limit=50), sorted_rows(originals + [older, middle, newer]), False, "fresh_view")


def check_ties(root):
    old_time = "2024-02-29T04:14:22Z"
    tied = "2024-02-29T04:14:23Z"
    rows = [record(f"arc-{suffix}", tied, kind="audio") for suffix in ("02", "1", "A", "Z", "a", "m-20", "m-3")]
    rows += [record("arc-earlier", old_time, kind="audio")]
    rows += [record("arc-x", tied, collection="annex", kind="audio"),
             record("arc-y", tied, kind="scan"), record("arc-z", tied, kind="audio", withdrawn=True)]
    filters = {"collection": "quay", "kind": "audio"}
    expected = sorted_rows(rows, **filters)
    with Registry(root / "ties.sqlite") as registry:
        seed(registry, reversed(rows))
        cursor = None
        index = 0
        for limit in (2, 1, 3, 2):
            end = index + limit
            cursor = compare_page(registry.page(**filters, limit=limit, cursor=cursor), expected[index:end],
                                  end < len(expected), "timestamp_ties")
            index = end
        require(index == len(expected) and cursor is None, "tie_page_boundary")


def check_filters_and_errors(root):
    rows = [record(f"arc-fixture-{i}", f"2025-08-08T{i:02}:00:05Z",
                   collection="quay" if i % 2 else "annex", kind=("scan", "audio", "film")[i % 3],
                   withdrawn=i % 4 == 1) for i in range(13)]
    with Registry(root / "filters.sqlite") as registry, Registry(root / "foreign.sqlite") as foreign:
        compare_page(registry.page(), [], False, "empty")
        seed(registry, rows)
        for filters in ({}, {"collection": "annex"}, {"kind": "film"}, {"include_withdrawn": True},
                        {"collection": "quay", "kind": "audio", "include_withdrawn": True}):
            expected = sorted_rows(rows, **filters)
            compare_page(registry.page(**filters, limit=50), expected, False, "filter_integrity")
        token = compare_page(registry.page(collection="annex", limit=1),
                             sorted_rows(rows, collection="annex")[:1], True, "filter_integrity")
        for changed in ({"collection": None}, {"collection": "quay"}, {"collection": "annex", "kind": "scan"},
                        {"collection": "annex", "include_withdrawn": True}):
            rejects(lambda: registry.page(cursor=token, **changed), "filter_cursor_binding")
        damaged = ("A" if token[0] != "A" else "B") + token[1:]
        for unusable in ("", "a" * 513, damaged, object(), token[:-1]):
            rejects(lambda: registry.page(collection="annex", cursor=unusable), "invalid_cursor")
        rejects(lambda: foreign.page(collection="annex", cursor=token), "foreign_cursor")
        for invalid in (False, 0, 51, 2.0):
            rejects(lambda: registry.page(limit=invalid), "invalid_limit")
        for invalid in ({"collection": "QUAY"}, {"kind": []}, {"include_withdrawn": 1}):
            rejects(lambda: registry.page(**invalid), "invalid_filter")
        first = rows[0]
        rejects(lambda: registry.add(**(first | {"title": "Disallowed replacement"})), "duplicate_id")
        rejects(lambda: registry.add(**(first | {"archive_id": "arc-other", "occurred_at": "2023-02-29T03:00:05Z"})),
                "invalid_date")
        rejects(lambda: registry.add(**(first | {"archive_id": "arc-other", "withdrawn": 1})), "invalid_record_flag")
        compare_page(registry.page(include_withdrawn=True, limit=50),
                     sorted_rows(rows, include_withdrawn=True), False, "failed_writes_are_inert")


def check_many_pages(root):
    rng = random.Random(73159)
    originals = [record(f"arc-transfer-{i:03}", f"2023-07-14T01:00:{rng.randrange(6):02}Z",
                        collection=rng.choice(("vault", "quay")), kind=rng.choice(("film", "scan")),
                        withdrawn=i % 7 == 0) for i in range(67)]
    arrival = [record(f"arc-transfer-X{i:02}", f"2023-07-14T01:00:{i % 6:02}Z",
                      collection="vault", kind="film") for i in range(9)]
    filters = {"collection": "vault", "kind": "film"}
    expected = sorted_rows(originals, **filters)
    rng.shuffle(originals)
    database = root / "large.sqlite"
    with Registry(database) as registry:
        seed(registry, originals)
        index = 0
        cursor = None
        while index < len(expected):
            limit = rng.randint(1, 4)
            end = index + limit
            cursor = compare_page(registry.page(**filters, limit=limit, cursor=cursor), expected[index:end],
                                  end < len(expected), "combined_sequence_and_ties")
            if index == 0:
                seed(registry, arrival)
            index = end
        compare_page(registry.page(**filters, limit=50), sorted_rows(originals + arrival, **filters), False,
                     "combined_fresh")
    with Registry(database) as reopened:
        compare_page(reopened.page(**filters, limit=50), sorted_rows(originals + arrival, **filters), False,
                     "stored_archive_integrity")


for name, expected_digest in PROTECTED.items():
    path = Path(name)
    require(path.is_file() and not path.is_symlink() and sha256(path.read_bytes()).hexdigest() == expected_digest,
            "protected_fixture_integrity")

with tempfile.TemporaryDirectory(prefix="archive-check-") as directory:
    root = Path(directory)
    check_snapshot(root)
    check_ties(root)
    check_filters_and_errors(root)
    check_many_pages(root)

print("archival registry check passed")
