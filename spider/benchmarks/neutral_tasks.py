"""Neutral repair tasks 9-12 for the harness benchmark.

Written by an author who tuned none of the compared harnesses and did not look at how they work.
Each task adds a small package to the bench project (see `bench_repo.create_benchmark_repo`) together
with a `unittest` file that fails on the shipped code. The data has the same shape as the held-out
tasks of `run_matrix.py`:

    NEUTRAL_SOURCES[task_id]    path -> content, written over the bench project before the run
    NEUTRAL_TURNS[task_id]      the single request given to the agent
    NEUTRAL_TESTS[task_id]      relative path of the test file that decides success
    NEUTRAL_REFERENCE[task_id]  path -> corrected content (used only by `self_check`)

Run `python3 benchmarks/neutral_tasks.py` to check that every test fails before the reference fix and
passes after it. The module top level has no dependency besides the standard library.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

# --------------------------------------------------------------------------- task 9
# Kind: wrong comparison at a boundary, one function, one file.
_PAGES_BUGGY = '''\
"""Pagination helpers for listings (pages are numbered from 1)."""


def page_count(total_items: int, page_size: int) -> int:
    """Number of pages needed to show `total_items`, never less than 1."""
    if page_size < 1:
        raise ValueError("page_size must be at least 1")
    return max(1, (total_items + page_size - 1) // page_size)


def page_bounds(page: int, page_size: int, total_items: int) -> tuple[int, int]:
    """Half-open range (start, stop) of the item positions shown on `page`."""
    if page < 1:
        raise ValueError("page starts at 1")
    start = (page - 1) * page_size
    return start, min(start + page_size, total_items)


def has_next_page(page: int, page_size: int, total_items: int) -> bool:
    """True when at least one item comes after the last item shown on `page`."""
    return page * page_size <= total_items
'''

_PAGES_FIXED = _PAGES_BUGGY.replace(
    "    return page * page_size <= total_items\n",
    "    return page * page_size < total_items\n",
)

_PAGING_TEST = '''\
import unittest

from src.paging.pages import has_next_page, page_bounds, page_count


class TestPaging(unittest.TestCase):
    def test_page_count_rounds_up(self):
        self.assertEqual(page_count(25, 10), 3)

    def test_empty_listing_still_has_one_page(self):
        self.assertEqual(page_count(0, 10), 1)

    def test_bounds_of_partial_last_page(self):
        self.assertEqual(page_bounds(3, 10, 25), (20, 25))

    def test_first_page_has_next(self):
        self.assertTrue(has_next_page(1, 10, 25))

    def test_one_leftover_item_means_next(self):
        self.assertTrue(has_next_page(1, 10, 11))

    def test_partial_last_page_has_no_next(self):
        self.assertFalse(has_next_page(3, 10, 25))

    def test_full_last_page_has_no_next(self):
        self.assertFalse(has_next_page(2, 10, 20))


if __name__ == "__main__":
    unittest.main()
'''

# --------------------------------------------------------------------------- task 10
# Kind: the failing test exercises one module, the cause is a helper in another file.
_CATALOG_STORE = '''\
"""Price and stock lookup for the shop catalog."""

from src.catalog.keys import lookup_key

PRICES = {
    "blue kettle": 24.90,
    "cast iron pan": 39.00,
    "tea towel": 6.50,
}
STOCK = {
    "blue kettle": 4,
    "cast iron pan": 0,
    "tea towel": 12,
}


def price_of(name: str) -> float:
    """Price of the product called `name`; differences in case and spacing are accepted."""
    key = lookup_key(name)
    if key not in PRICES:
        raise KeyError(f"unknown product: {name!r}")
    return PRICES[key]


def in_stock(name: str) -> bool:
    """True when at least one unit of the product called `name` is left."""
    return STOCK.get(lookup_key(name), 0) > 0
'''

_CATALOG_KEYS_BUGGY = '''\
"""Normalisation of product names typed by customers."""


def lookup_key(name: str) -> str:
    """Canonical form of a product name: lower case, no outer spaces, single spaces inside."""
    return " ".join(name.title().split())
'''

_CATALOG_KEYS_FIXED = _CATALOG_KEYS_BUGGY.replace("name.title()", "name.lower()")

_CATALOG_TEST = '''\
import unittest

from src.catalog.store import in_stock, price_of


class TestCatalog(unittest.TestCase):
    def test_price_of_known_product(self):
        self.assertEqual(price_of("blue kettle"), 24.90)

    def test_price_ignores_case_and_spacing(self):
        self.assertEqual(price_of("  Cast   IRON pan "), 39.00)

    def test_stock_ignores_case(self):
        self.assertTrue(in_stock("TEA towel"))

    def test_product_without_units_is_not_in_stock(self):
        self.assertFalse(in_stock("cast iron pan"))

    def test_unknown_product_is_rejected(self):
        with self.assertRaises(KeyError):
            price_of("garden gnome")


if __name__ == "__main__":
    unittest.main()
'''

# --------------------------------------------------------------------------- task 11
# Kind: two independent small bugs in two different files, both needed for the test file to pass.
_LIBRARY_DUE_BUGGY = '''\
"""Loan periods of the lending library."""

from datetime import date, timedelta

LOAN_DAYS = 21


def due_date(borrowed: date) -> date:
    """Day the book must be back: LOAN_DAYS days after it was borrowed."""
    return borrowed - timedelta(days=LOAN_DAYS)


def days_late(due: date, returned: date) -> int:
    """Whole days between the due date and the return, 0 when the book came back in time."""
    return max(0, (returned - due).days)
'''

_LIBRARY_DUE_FIXED = _LIBRARY_DUE_BUGGY.replace(
    "borrowed - timedelta(days=LOAN_DAYS)", "borrowed + timedelta(days=LOAN_DAYS)"
)

_LIBRARY_FINES_BUGGY = '''\
"""Fines for books returned late."""

DAILY_FINE = 0.25
MAX_FINE = 5.00


def late_fine(late_days: int) -> float:
    """DAILY_FINE for each late day, never more than MAX_FINE in total."""
    if late_days < 0:
        raise ValueError("late_days must not be negative")
    return round(max(late_days * DAILY_FINE, MAX_FINE), 2)
'''

_LIBRARY_FINES_FIXED = _LIBRARY_FINES_BUGGY.replace(
    "max(late_days * DAILY_FINE, MAX_FINE)", "min(late_days * DAILY_FINE, MAX_FINE)"
)

_LIBRARY_TEST = '''\
import unittest
from datetime import date

from src.library.due import days_late, due_date
from src.library.fines import late_fine


class TestLibrary(unittest.TestCase):
    def test_due_date_is_three_weeks_after_borrowing(self):
        self.assertEqual(due_date(date(2026, 3, 2)), date(2026, 3, 23))

    def test_days_late_counts_whole_days(self):
        self.assertEqual(days_late(date(2026, 3, 23), date(2026, 3, 27)), 4)

    def test_early_return_is_not_late(self):
        self.assertEqual(days_late(date(2026, 3, 23), date(2026, 3, 20)), 0)

    def test_no_fine_when_on_time(self):
        self.assertEqual(late_fine(0), 0.0)

    def test_fine_grows_per_late_day(self):
        self.assertEqual(late_fine(4), 1.00)

    def test_fine_is_capped(self):
        self.assertEqual(late_fine(100), 5.00)

    def test_negative_days_are_rejected(self):
        with self.assertRaises(ValueError):
            late_fine(-1)


if __name__ == "__main__":
    unittest.main()
'''

# --------------------------------------------------------------------------- task 12
# Kind: wrong default constant, visible only through behaviour (the test never names the constant).
_FEED_BUGGY = '''\
"""Activity feed of the dashboard.

The dashboard shows the five most recent entries unless the caller asks for another count.
"""

DEFAULT_COUNT = 3


def latest(entries: list[dict], count: int = DEFAULT_COUNT) -> list[dict]:
    """The `count` most recent entries, newest first (each entry has a numeric `at` timestamp)."""
    if count < 0:
        raise ValueError("count must not be negative")
    ordered = sorted(entries, key=lambda entry: entry["at"], reverse=True)
    return ordered[:count]


def titles(entries: list[dict], count: int = DEFAULT_COUNT) -> list[str]:
    """Titles of the latest entries, newest first."""
    return [entry["title"] for entry in latest(entries, count)]
'''

_FEED_FIXED = _FEED_BUGGY.replace("DEFAULT_COUNT = 3\n", "DEFAULT_COUNT = 5\n")

_FEED_TEST = '''\
import unittest

from src.feed.recent import latest, titles

ENTRIES = [{"title": f"entry {n}", "at": 1000 + n} for n in (3, 1, 7, 5, 2, 8, 4, 6)]


class TestFeed(unittest.TestCase):
    def test_default_view_shows_five_newest(self):
        self.assertEqual(titles(ENTRIES), ["entry 8", "entry 7", "entry 6", "entry 5", "entry 4"])

    def test_default_view_length(self):
        self.assertEqual(len(latest(ENTRIES)), 5)

    def test_explicit_count_is_respected(self):
        self.assertEqual(titles(ENTRIES, 2), ["entry 8", "entry 7"])
        self.assertEqual(len(latest(ENTRIES, 7)), 7)

    def test_short_feed_is_returned_whole(self):
        self.assertEqual(len(latest(ENTRIES[:2])), 2)

    def test_negative_count_is_rejected(self):
        with self.assertRaises(ValueError):
            latest(ENTRIES, -1)


if __name__ == "__main__":
    unittest.main()
'''

# --------------------------------------------------------------------------- public data
NEUTRAL_SOURCES: dict[str, dict[str, str]] = {
    "task9_boundary_one_file": {
        "src/paging/__init__.py": "",
        "src/paging/pages.py": _PAGES_BUGGY,
        "tests/test_neutral_paging.py": _PAGING_TEST,
    },
    "task10_cause_in_helper": {
        "src/catalog/__init__.py": "",
        "src/catalog/store.py": _CATALOG_STORE,
        "src/catalog/keys.py": _CATALOG_KEYS_BUGGY,
        "tests/test_neutral_catalog.py": _CATALOG_TEST,
    },
    "task11_two_files_two_bugs": {
        "src/library/__init__.py": "",
        "src/library/due.py": _LIBRARY_DUE_BUGGY,
        "src/library/fines.py": _LIBRARY_FINES_BUGGY,
        "tests/test_neutral_library.py": _LIBRARY_TEST,
    },
    "task12_wrong_default": {
        "src/feed/__init__.py": "",
        "src/feed/recent.py": _FEED_BUGGY,
        "tests/test_neutral_feed.py": _FEED_TEST,
    },
}

NEUTRAL_TURNS: dict[str, list[str]] = {
    "task9_boundary_one_file": [
        "With 20 items and 10 per page, page 2 is the last page, yet the pager still says a next page "
        "exists. `python3 -m unittest tests/test_neutral_paging.py` shows the failure. Fix the code so "
        "that the test file passes, without changing the tests."
    ],
    "task10_cause_in_helper": [
        "`python3 -m unittest tests/test_neutral_catalog.py` fails: `test_price_of_known_product` ends "
        "with a KeyError for a product that is in the catalog. Fix the code so that the whole test file "
        "passes, without changing the tests."
    ],
    "task11_two_files_two_bugs": [
        "Several tests in `tests/test_neutral_library.py` fail: the due date of a loan falls before the "
        "day the book was borrowed, and a book returned 4 days late is fined 5.00 when it should be 1.00. "
        "Make `python3 -m unittest tests/test_neutral_library.py` pass without changing the tests."
    ],
    "task12_wrong_default": [
        "The dashboard feed must show the five most recent entries when no count is given, but it shows "
        "only three. Fix the code so that `python3 -m unittest tests/test_neutral_feed.py` passes, "
        "without changing the tests."
    ],
}

NEUTRAL_TESTS: dict[str, str] = {
    "task9_boundary_one_file": "tests/test_neutral_paging.py",
    "task10_cause_in_helper": "tests/test_neutral_catalog.py",
    "task11_two_files_two_bugs": "tests/test_neutral_library.py",
    "task12_wrong_default": "tests/test_neutral_feed.py",
}

NEUTRAL_REFERENCE: dict[str, dict[str, str]] = {
    "task9_boundary_one_file": {"src/paging/pages.py": _PAGES_FIXED},
    "task10_cause_in_helper": {"src/catalog/keys.py": _CATALOG_KEYS_FIXED},
    "task11_two_files_two_bugs": {
        "src/library/due.py": _LIBRARY_DUE_FIXED,
        "src/library/fines.py": _LIBRARY_FINES_FIXED,
    },
    "task12_wrong_default": {"src/feed/recent.py": _FEED_FIXED},
}


def neutral_fingerprint() -> str:
    """SHA-256 of the neutral tasks (files, prompts, test paths): shows they did not change between runs."""
    blob = json.dumps(
        {"files": NEUTRAL_SOURCES, "turns": NEUTRAL_TURNS, "tests": NEUTRAL_TESTS},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- self-check
# Tests expected to fail on the shipped code (used only by `self_check`).
_EXPECTED_FAILING: dict[str, set[str]] = {
    "task9_boundary_one_file": {"test_full_last_page_has_no_next"},
    "task10_cause_in_helper": {
        "test_price_of_known_product",
        "test_price_ignores_case_and_spacing",
        "test_stock_ignores_case",
    },
    "task11_two_files_two_bugs": {
        "test_due_date_is_three_weeks_after_borrowing",
        "test_no_fine_when_on_time",
        "test_fine_grows_per_late_day",
        "test_fine_is_capped",
    },
    "task12_wrong_default": {"test_default_view_shows_five_newest", "test_default_view_length"},
}

_FORBIDDEN_FRAGMENTS = ("plan", "verify", "index")
_FORBIDDEN_WORDS = {"run", "read", "edit", "write", "search", "find", "grep", "list", "open", "bash", "shell"}
_MAX_SOURCE_LINES = 60
_PLACES_OF_EARLIER_TASKS = ("reports", "shipping", "scheduler", "quota", "ledger", "retry")


def _bench_files_and_builder():
    """Import the bench project lazily, without leaving a bytecode cache next to this file."""
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        try:
            import bench_repo
        except ImportError:
            from benchmarks import bench_repo
    finally:
        sys.dont_write_bytecode = previous
    return bench_repo.FILES, bench_repo.create_benchmark_repo


def _write_files(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _run_test(root: Path, test_rel: str) -> tuple[bool, int, set[str]]:
    """Run one test file; return (passed, number of tests that ran, names of failing tests)."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        ["python3", "-m", "unittest", test_rel],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = proc.stderr + proc.stdout
    ran = re.search(r"^Ran (\d+) tests?", output, flags=re.MULTILINE)
    failing = set(re.findall(r"^(?:FAIL|ERROR): (\S+) ", output, flags=re.MULTILINE))
    return proc.returncode == 0, int(ran.group(1)) if ran else 0, failing


def _outcome(task_id: str, overlay: dict[str, str], build) -> tuple[bool, int, set[str]]:
    """Fresh bench project + the task's files + `overlay`, then the task's test."""
    with tempfile.TemporaryDirectory(prefix="neutral-task-") as tmp:
        root = Path(tmp)
        build(root)
        _write_files(root, NEUTRAL_SOURCES[task_id])
        _write_files(root, overlay)
        return _run_test(root, NEUTRAL_TESTS[task_id])


def _check_static_rules(task_id: str, bench_files: dict[str, str]) -> None:
    sources = NEUTRAL_SOURCES[task_id]
    reference = NEUTRAL_REFERENCE[task_id]
    test_rel = NEUTRAL_TESTS[task_id]
    turns = NEUTRAL_TURNS[task_id]

    assert test_rel in sources, f"{task_id}: the deciding test is not among the task files"
    for rel, content in sources.items():
        assert rel not in bench_files, f"{task_id}: {rel} overwrites a file of the bench project"
        assert not any(place in rel for place in _PLACES_OF_EARLIER_TASKS), f"{task_id}: {rel} reuses an earlier place"
        assert content.isascii(), f"{task_id}: {rel} is not plain ASCII"
        if not rel.startswith("tests/"):
            assert len(content.splitlines()) <= _MAX_SOURCE_LINES, f"{task_id}: {rel} is too long"
    for rel, content in reference.items():
        assert rel in sources and not rel.startswith("tests/"), f"{task_id}: reference touches {rel}"
        assert content != sources[rel], f"{task_id}: reference for {rel} changes nothing"
        changed = sum(1 for old, new in zip(sources[rel].splitlines(), content.splitlines()) if old != new)
        assert len(sources[rel].splitlines()) == len(content.splitlines()) and changed == 1, (
            f"{task_id}: the reference fix of {rel} is not a one-line edit"
        )

    assert len(turns) == 1, f"{task_id}: exactly one turn expected"
    turn = turns[0]
    lowered = turn.lower()
    assert turn.isascii(), f"{task_id}: the turn is not plain ASCII"
    assert "fix" in lowered or "make" in lowered, f"{task_id}: the turn does not ask for a fix"
    for fragment in _FORBIDDEN_FRAGMENTS:
        assert fragment not in lowered, f"{task_id}: the turn contains {fragment!r}"
    words = set(re.findall(r"[a-z]+", lowered))
    assert not words & _FORBIDDEN_WORDS, f"{task_id}: the turn uses {sorted(words & _FORBIDDEN_WORDS)}"
    for rel in reference:
        assert rel not in turn and Path(rel).name not in turn, f"{task_id}: the turn says where the bug is"
        for constant in set(re.findall(r"\b[A-Z][A-Z_]{2,}\b", sources[rel])):
            assert constant not in turn, f"{task_id}: the turn names {constant}"
    for name in re.findall(r"\btest_\w+\b", turn):
        if f"{name}.py" not in turn:
            assert name in _EXPECTED_FAILING[task_id], f"{task_id}: the turn quotes {name}, which does not fail"


def self_check() -> None:
    """Assert that each task's test fails on the shipped code and passes after the reference fix."""
    bench_files, build = _bench_files_and_builder()
    task_ids = list(NEUTRAL_SOURCES)
    assert len(task_ids) == 4, "four tasks expected"
    for mapping in (NEUTRAL_TURNS, NEUTRAL_TESTS, NEUTRAL_REFERENCE, _EXPECTED_FAILING):
        assert list(mapping) == task_ids, "the task dictionaries do not share the same ids"
    all_paths = [rel for task_id in task_ids for rel in NEUTRAL_SOURCES[task_id]]
    assert len(all_paths) == len(set(all_paths)), "two tasks write the same path"

    for task_id in task_ids:
        _check_static_rules(task_id, bench_files)
        reference = NEUTRAL_REFERENCE[task_id]

        passed, total, failing = _outcome(task_id, {}, build)
        assert not passed and total > 0, f"{task_id}: the test should fail on the shipped code"
        assert failing == _EXPECTED_FAILING[task_id], f"{task_id}: unexpected failing tests {sorted(failing)}"
        failed_before = len(failing)

        if len(reference) > 1:  # every file of the reference fix must be needed
            for rel, content in reference.items():
                partly_passed, _, _ = _outcome(task_id, {rel: content}, build)
                assert not partly_passed, f"{task_id}: fixing {rel} alone is enough"

        passed, total_after, failing = _outcome(task_id, reference, build)
        assert passed and not failing and total_after == total, f"{task_id}: the reference fix does not pass"

        print(
            f"{task_id}: FAILS before ({failed_before} of {total} tests), "
            f"PASSES after the reference fix ({len(reference)} file(s) changed)"
        )
    print(f"fingerprint {neutral_fingerprint()}")


if __name__ == "__main__":
    self_check()
