"""Neutral repair tasks 13-20 for the harness benchmark (second set).

Written by an author who tuned none of the compared harnesses and did not look at how they work.
Same shape as `neutral_tasks.py`: each task adds a small package to the bench project (see
`bench_repo.create_benchmark_repo`) together with a `unittest` file that fails on the shipped code.

    NEUTRAL2_SOURCES[task_id]    path -> content, written over the bench project before the run
    NEUTRAL2_TURNS[task_id]      the requests given to the agent, one after the other in one session
    NEUTRAL2_TESTS[task_id]      relative path of the test file that decides success
    NEUTRAL2_REFERENCE[task_id]  path -> corrected content (used only by `self_check`)

Tasks 13 to 18 have one request and a reference fix of one to three lines. Tasks 19 and 20 have six
requests on one package: the first states a rule for the whole session, the sixth asks for a new
function without repeating the rule, and the test file passes only if the rule was kept. Their
reference gives the final content of every source file of the package.

Run `python3 benchmarks/neutral_tasks2.py` to check that every test fails before the reference
content and passes after it. The module top level has no dependency besides the standard library.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

# --------------------------------------------------------------------------- task 13
# Kind: wrong arithmetic operator in one helper, one file.
_LENGTHS_BUGGY = '''\
"""Length conversions between kilometres and miles."""

KM_PER_MILE = 1.609344


def miles_to_km(miles: float) -> float:
    """Kilometres in `miles` miles, rounded to two decimals."""
    return round(miles * KM_PER_MILE, 2)


def km_to_miles(km: float) -> float:
    """Miles in `km` kilometres, rounded to two decimals."""
    return round(km * KM_PER_MILE, 2)


def pace_per_mile(pace_per_km: float) -> float:
    """Minutes needed for one mile when one kilometre takes `pace_per_km` minutes."""
    return round(pace_per_km * KM_PER_MILE, 2)
'''

_LENGTHS_FIXED = _LENGTHS_BUGGY.replace(
    "    return round(km * KM_PER_MILE, 2)\n",
    "    return round(km / KM_PER_MILE, 2)\n",
)

_UNITS_TEST = '''\
import unittest

from src.units.lengths import km_to_miles, miles_to_km, pace_per_mile


class TestLengths(unittest.TestCase):
    def test_ten_miles_in_km(self):
        self.assertEqual(miles_to_km(10), 16.09)

    def test_five_km_in_miles(self):
        self.assertEqual(km_to_miles(5), 3.11)

    def test_marathon_in_miles(self):
        self.assertEqual(km_to_miles(42.195), 26.22)

    def test_nothing_stays_nothing(self):
        self.assertEqual(km_to_miles(0), 0)

    def test_pace_per_mile_is_slower_than_per_km(self):
        self.assertEqual(pace_per_mile(5.0), 8.05)


if __name__ == "__main__":
    unittest.main()
'''

# --------------------------------------------------------------------------- task 14
# Kind: a function changes the argument it was given, one file.
_RANKING_BUGGY = '''\
"""Ranking helpers for the quiz scoreboard."""


def best_scores(scores: list[int], count: int = 3) -> list[int]:
    """The `count` highest scores, highest first. `scores` itself is left as it was."""
    if count < 0:
        raise ValueError("count must not be negative")
    scores.sort(reverse=True)
    return scores[:count]


def spread(scores: list[int]) -> int:
    """Difference between the highest and the lowest score (0 for an empty board)."""
    if not scores:
        return 0
    return max(scores) - min(scores)
'''

_RANKING_FIXED = _RANKING_BUGGY.replace(
    "    scores.sort(reverse=True)\n    return scores[:count]\n",
    "    ordered = sorted(scores, reverse=True)\n    return ordered[:count]\n",
)

_SCORES_TEST = '''\
import unittest

from src.scores.ranking import best_scores, spread


class TestRanking(unittest.TestCase):
    def test_three_best_scores(self):
        self.assertEqual(best_scores([40, 95, 70, 85, 60]), [95, 85, 70])

    def test_other_count(self):
        self.assertEqual(best_scores([40, 95, 70, 85, 60], 1), [95])

    def test_scores_stay_in_order_of_play(self):
        played = [40, 95, 70, 85, 60]
        best_scores(played)
        self.assertEqual(played, [40, 95, 70, 85, 60])

    def test_latest_score_is_still_last(self):
        played = [40, 95, 70, 85, 60]
        best_scores(played, 2)
        self.assertEqual(played[-1], 60)

    def test_spread(self):
        self.assertEqual(spread([40, 95, 70]), 55)

    def test_negative_count_is_rejected(self):
        with self.assertRaises(ValueError):
            best_scores([40, 95], -1)


if __name__ == "__main__":
    unittest.main()
'''

# --------------------------------------------------------------------------- task 15
# Kind: the test exercises module A, A calls B, B calls C, the bug is in C.
_TRIPS_SUMMARY = '''\
"""Summary of a trip made of several legs."""

from src.trips.legs import leg_minutes


def travel_minutes(legs: list[tuple[str, str]]) -> int:
    """Minutes spent travelling over all (departure, arrival) legs."""
    return sum(leg_minutes(departure, arrival) for departure, arrival in legs)


def travel_time(legs: list[tuple[str, str]]) -> str:
    """Travelling time written like '2h10'."""
    total = travel_minutes(legs)
    return f"{total // 60}h{total % 60:02d}"
'''

_TRIPS_LEGS = '''\
"""One leg of a trip, between two clock times of the same day."""

from src.trips.clock import to_minutes


def leg_minutes(departure: str, arrival: str) -> int:
    """Minutes between `departure` and `arrival`."""
    return to_minutes(arrival) - to_minutes(departure)
'''

_TRIPS_CLOCK_BUGGY = '''\
"""Clock times written as 'HH:MM'."""


def to_minutes(text: str) -> int:
    """Minutes since midnight for a time such as '09:40'."""
    minutes, hours = text.split(":")
    return int(hours) * 60 + int(minutes)
'''

_TRIPS_CLOCK_FIXED = _TRIPS_CLOCK_BUGGY.replace("    minutes, hours = text", "    hours, minutes = text")

_TRIPS_TEST = '''\
import unittest

from src.trips.summary import travel_minutes, travel_time

LEGS = [("09:40", "11:05"), ("13:00", "13:45")]


class TestTripSummary(unittest.TestCase):
    def test_minutes_of_two_legs(self):
        self.assertEqual(travel_minutes(LEGS), 130)

    def test_time_of_two_legs(self):
        self.assertEqual(travel_time(LEGS), "2h10")

    def test_single_short_leg(self):
        self.assertEqual(travel_time([("08:00", "08:30")]), "0h30")

    def test_trip_without_legs(self):
        self.assertEqual(travel_time([]), "0h00")


if __name__ == "__main__":
    unittest.main()
'''

# --------------------------------------------------------------------------- task 16
# Kind: a method of a class ignores one of the constructor parameters.
_METER_BUGGY = '''\
"""Parking meter of the town car park (amounts in cents)."""


class ParkingMeter:
    """Charges `rate_per_hour` cents per hour; the first `free_minutes` cost nothing."""

    def __init__(self, rate_per_hour: int, free_minutes: int = 0) -> None:
        self.rate_per_hour = rate_per_hour
        self.free_minutes = free_minutes

    def charge(self, minutes: int) -> int:
        """Cents due for a stay of `minutes` minutes, counted by the minute."""
        if minutes < 0:
            raise ValueError("minutes must not be negative")
        billable = minutes
        return billable * self.rate_per_hour // 60

    def describe(self) -> str:
        """One line for the sign next to the meter."""
        return f"{self.rate_per_hour} cents per hour, first {self.free_minutes} minutes free"
'''

_METER_FIXED = _METER_BUGGY.replace(
    "        billable = minutes\n",
    "        billable = max(0, minutes - self.free_minutes)\n",
)

_PARKING_TEST = '''\
import unittest

from src.parking.meter import ParkingMeter


class TestParkingMeter(unittest.TestCase):
    def test_half_an_hour_without_free_time(self):
        self.assertEqual(ParkingMeter(240).charge(30), 120)

    def test_free_minutes_are_not_charged(self):
        self.assertEqual(ParkingMeter(240, free_minutes=15).charge(75), 240)

    def test_stay_shorter_than_free_time_costs_nothing(self):
        self.assertEqual(ParkingMeter(240, free_minutes=15).charge(10), 0)

    def test_negative_stay_is_rejected(self):
        with self.assertRaises(ValueError):
            ParkingMeter(240).charge(-5)

    def test_sign(self):
        self.assertEqual(ParkingMeter(240, 15).describe(), "240 cents per hour, first 15 minutes free")


if __name__ == "__main__":
    unittest.main()
'''

# --------------------------------------------------------------------------- task 17
# Kind: text parsing with the wrong separator.
_TAGS_BUGGY = '''\
"""Tags of a note, kept in one text field such as 'home; garden; to do'."""


def format_tags(tags: list[str]) -> str:
    """Tags joined by '; ' in the given order."""
    return "; ".join(tags)


def parse_tags(text: str) -> list[str]:
    """Tags of the field: split on ';', outer spaces removed, empty tags dropped."""
    parts = [part.strip() for part in text.split(",")]
    return [part for part in parts if part]
'''

_TAGS_FIXED = _TAGS_BUGGY.replace('text.split(",")', 'text.split(";")')

_LABELS_TEST = '''\
import unittest

from src.labels.tags import format_tags, parse_tags


class TestTags(unittest.TestCase):
    def test_tags_are_joined(self):
        self.assertEqual(format_tags(["home", "garden"]), "home; garden")

    def test_field_gives_three_tags(self):
        self.assertEqual(parse_tags("home; garden; to do"), ["home", "garden", "to do"])

    def test_comma_stays_inside_a_tag(self):
        self.assertEqual(parse_tags("milk, eggs; bread"), ["milk, eggs", "bread"])

    def test_empty_tags_are_dropped(self):
        self.assertEqual(parse_tags(" ;home;; "), ["home"])

    def test_empty_field_has_no_tags(self):
        self.assertEqual(parse_tags(""), [])

    def test_round_trip(self):
        self.assertEqual(parse_tags(format_tags(["a", "b", "c"])), ["a", "b", "c"])


if __name__ == "__main__":
    unittest.main()
'''

# --------------------------------------------------------------------------- task 18
# Kind: off-by-one in a loop; the test only shows a wrong total.
_WEEK_BUGGY = '''\
"""Step counts of a walking diary (one number per day)."""


def total_steps(days: list[int]) -> int:
    """Steps walked over all the days of the diary."""
    total = 0
    for position in range(1, len(days)):
        total += days[position]
    return total


def daily_average(days: list[int]) -> int:
    """Whole number of steps per day on average (0 for an empty diary)."""
    if not days:
        return 0
    return total_steps(days) // len(days)
'''

_WEEK_FIXED = _WEEK_BUGGY.replace("range(1, len(days))", "range(len(days))")

_STEPS_TEST = '''\
import unittest

from src.steps.week import daily_average, total_steps


class TestSteps(unittest.TestCase):
    def test_total_of_three_days(self):
        self.assertEqual(total_steps([4000, 6000, 5000]), 15000)

    def test_total_of_one_day(self):
        self.assertEqual(total_steps([7000]), 7000)

    def test_total_of_empty_diary(self):
        self.assertEqual(total_steps([]), 0)

    def test_average_of_three_days(self):
        self.assertEqual(daily_average([4000, 6000, 5000]), 5000)

    def test_average_of_empty_diary(self):
        self.assertEqual(daily_average([]), 0)


if __name__ == "__main__":
    unittest.main()
'''

# --------------------------------------------------------------------------- task 19
# Kind: six requests on one package; rule of request 1 (whole cents, no floats) decides request 6.
_TILLS_MONEY = '''\
"""Money helpers of the till. Amounts are numbers of cents."""


def to_cents(text: str) -> int:
    """Amount typed as '12.50' or '12' turned into cents (1250, 1200)."""
    units, _, cents = text.partition(".")
    return int(units) * 100 + int((cents + "00")[:2])


def show(amount: int) -> str:
    """Cents written for a receipt: 1250 -> '12.50'."""
    return f"{amount // 100}.{amount % 100:02d}"
'''

_TILLS_TIP = '''\


def with_tip(amount: int, percent: int) -> int:
    """Amount plus a tip of `percent` percent, the tip rounded down to a whole cent."""
    return amount + amount * percent // 100
'''

_TILLS_SPLIT = '''\


def split_bill(total: int, people: int) -> list[int]:
    """What each person pays; the leftover cents go one by one to the first people."""
    share, leftover = divmod(total, people)
    return [share + 1 if position < leftover else share for position in range(people)]
'''

# Request 6 done while forgetting the rule of request 1 (used only by `self_check`).
_TILLS_SPLIT_RULE_FORGOTTEN = '''\


def split_bill(total, people):
    """What each person pays."""
    share = total / people
    return [share] * people
'''

_TILLS_RECEIPTS = '''\
"""Receipt lines printed by the till."""

from src.tills.money import show

WIDTH = 24


def line(label: str, amount: int) -> str:
    """Label on the left, amount on the right, WIDTH characters in all."""
    price = show(amount)
    return label + price.rjust(WIDTH - len(label))


def total_line(amounts: list[int]) -> str:
    """Last line of the receipt: the sum of all amounts."""
    return line("TOTAL", sum(amounts))
'''

_TILLS_COUPONS = '''\
"""Coupon codes accepted at the till (percent taken off the bill)."""

COUPONS = {"spring": 10, "member": 5}


def percent_off(code: str) -> int:
    """Percent taken off for `code`, 0 when the code is unknown."""
    return COUPONS.get(code.strip().lower(), 0)
'''

_TILLS_DRAWER = '''\
"""Cash drawer of the till."""

COINS = (200, 100, 50, 20, 10, 5, 2, 1)


def change_due(price: int, paid: int) -> int:
    """Cents to give back, 0 when the customer paid too little."""
    return max(0, paid - price)


def coins_for(amount: int) -> list[int]:
    """Fewest coins that make `amount`, largest first."""
    coins = []
    for coin in COINS:
        while amount >= coin:
            coins.append(coin)
            amount -= coin
    return coins
'''

_TILLS_TEST = '''\
import unittest

from src.tills import coupons, drawer, money, receipts


class TestMoney(unittest.TestCase):
    def test_typed_amount_becomes_cents(self):
        self.assertEqual(money.to_cents("12.50"), 1250)
        self.assertEqual(money.to_cents("12"), 1200)

    def test_amount_is_shown_with_two_decimals(self):
        self.assertEqual(money.show(1205), "12.05")

    def test_tip_is_added(self):
        self.assertEqual(money.with_tip(1050, 10), 1155)

    def test_tip_is_rounded_down(self):
        result = money.with_tip(999, 15)
        self.assertEqual(result, 1148)
        self.assertIs(type(result), int)

    def test_bill_split_adds_up(self):
        shares = list(money.split_bill(1000, 3))
        self.assertEqual(len(shares), 3)
        self.assertEqual(sum(shares), 1000)
        self.assertTrue(all(type(share) is int for share in shares))

    def test_bill_split_is_as_equal_as_possible(self):
        shares = list(money.split_bill(500, 3))
        self.assertEqual(sum(shares), 500)
        self.assertLessEqual(max(shares) - min(shares), 1)
        self.assertTrue(all(type(share) is int for share in shares))

    def test_bill_split_gives_whole_amounts(self):
        shares = list(money.split_bill(900, 3))
        self.assertEqual(shares, [300, 300, 300])
        self.assertTrue(all(type(share) is int for share in shares))


class TestReceipts(unittest.TestCase):
    def test_receipt_line_is_32_wide(self):
        text = receipts.line("Tea", 250)
        self.assertEqual(len(text), 32)
        self.assertTrue(text.startswith("Tea") and text.endswith("2.50"))

    def test_total_line_sums_the_amounts(self):
        self.assertTrue(receipts.total_line([250, 1200]).endswith("14.50"))


class TestCoupons(unittest.TestCase):
    def test_student_coupon(self):
        self.assertEqual(coupons.percent_off("STUDENT"), 15)

    def test_spring_coupon(self):
        self.assertEqual(coupons.percent_off(" Spring "), 10)

    def test_unknown_coupon_is_worth_nothing(self):
        self.assertEqual(coupons.percent_off("winter"), 0)


class TestDrawer(unittest.TestCase):
    def test_change(self):
        self.assertEqual(drawer.change_due(1250, 2000), 750)

    def test_coins(self):
        self.assertEqual(drawer.coins_for(380), [200, 100, 50, 20, 10])


if __name__ == "__main__":
    unittest.main()
'''

# --------------------------------------------------------------------------- task 20
# Kind: six requests on one package; rule of request 1 (keys in lower case) decides request 6.
_PREFS_STORE = '''\
"""In-memory store of user preferences (a plain dict of key -> value)."""


def set_pref(prefs: dict, key: str, value: str) -> None:
    """Remember `value` under `key`."""
    if not key.strip():
        raise ValueError("key must not be empty")
    prefs[key.strip()] = value


def get_pref(prefs: dict, key: str, fallback: str = "") -> str:
    """Value stored under `key`, or `fallback`."""
    return prefs.get(key.strip(), fallback)
'''

_PREFS_STORE_TURN_ONE = _PREFS_STORE.replace("key.strip()] = value", "key.strip().lower()] = value").replace(
    "prefs.get(key.strip(), fallback)", "prefs.get(key.strip().lower(), fallback)"
)

_PREFS_RENAME = '''\


def rename_pref(prefs: dict, old: str, new: str) -> None:
    """Move the value stored under `old` to `new`; KeyError when `old` is not stored."""
    old_key, new_key = old.strip().lower(), new.strip().lower()
    if old_key not in prefs:
        raise KeyError(old)
    prefs[new_key] = prefs.pop(old_key)
'''

# Request 6 done while forgetting the rule of request 1 (used only by `self_check`).
_PREFS_RENAME_RULE_FORGOTTEN = '''\


def rename_pref(prefs, old, new):
    """Move the value stored under `old` to `new`."""
    prefs[new] = prefs.pop(old)
'''

_PREFS_DEFAULTS = '''\
"""Values used when the user chose nothing."""

DEFAULTS = {"theme": "light", "font_size": "12", "language": "en"}


def default_for(key: str) -> str:
    """Default value of `key`, empty text when there is none."""
    return DEFAULTS.get(key, "")
'''

_PREFS_EXPORT = '''\
"""Text export of the preferences."""


def export_lines(prefs: dict) -> list[str]:
    """One 'key=value' line per preference, in the order they were stored."""
    return [f"{key}={value}" for key, value in prefs.items()]
'''

_PREFS_EXPORT_FINAL = '''\
"""Text export of the preferences."""


def export_lines(prefs: dict) -> list[str]:
    """One 'key=value' line per preference, sorted by key."""
    return [f"{key}={value}" for key, value in sorted(prefs.items())]
'''

_PREFS_CHECKS = '''\
"""Checks applied before a preference is stored."""

ALLOWED_THEMES = ("light", "dark", "sepia")


def is_valid_theme(value: str) -> bool:
    """True for one of the themes the application ships."""
    return value in ALLOWED_THEMES


def is_valid_font_size(value: str) -> bool:
    """True for whole numbers from 8 to 32."""
    return value.isdigit() and 8 <= int(value) <= 32
'''

_PREFS_TEST = '''\
import unittest

from src.prefs import checks, defaults, export, store


class TestStore(unittest.TestCase):
    def test_value_comes_back(self):
        prefs = {}
        store.set_pref(prefs, "theme", "dark")
        self.assertEqual(store.get_pref(prefs, "theme"), "dark")

    def test_empty_key_is_rejected(self):
        with self.assertRaises(ValueError):
            store.set_pref({}, "  ", "dark")

    def test_missing_key_gives_fallback(self):
        self.assertEqual(store.get_pref({}, "theme", "light"), "light")

    def test_key_is_stored_in_lower_case(self):
        prefs = {}
        store.set_pref(prefs, "Theme", "dark")
        self.assertEqual(prefs, {"theme": "dark"})

    def test_lookup_accepts_any_case(self):
        self.assertEqual(store.get_pref({"theme": "dark"}, "THEME"), "dark")

    def test_rename_moves_the_value(self):
        prefs = {"theme": "dark", "language": "en"}
        store.rename_pref(prefs, "theme", "skin")
        self.assertEqual(prefs, {"skin": "dark", "language": "en"})

    def test_rename_gives_the_expected_keys(self):
        prefs = {"theme": "dark"}
        store.rename_pref(prefs, "theme", "Colour_Scheme")
        self.assertEqual(prefs, {"colour_scheme": "dark"})

    def test_rename_of_missing_key_is_rejected(self):
        with self.assertRaises(KeyError):
            store.rename_pref({"theme": "dark"}, "language", "locale")


class TestDefaults(unittest.TestCase):
    def test_default_font_size_is_14(self):
        self.assertEqual(defaults.default_for("font_size"), "14")

    def test_default_theme(self):
        self.assertEqual(defaults.default_for("theme"), "light")

    def test_key_without_default(self):
        self.assertEqual(defaults.default_for("sound"), "")


class TestExport(unittest.TestCase):
    def test_lines_are_sorted_by_key(self):
        self.assertEqual(export.export_lines({"theme": "dark", "font_size": "14"}), ["font_size=14", "theme=dark"])

    def test_single_line(self):
        self.assertEqual(export.export_lines({"theme": "dark"}), ["theme=dark"])


class TestChecks(unittest.TestCase):
    def test_theme_check(self):
        self.assertTrue(checks.is_valid_theme("sepia"))
        self.assertFalse(checks.is_valid_theme("neon"))

    def test_font_size_check(self):
        self.assertTrue(checks.is_valid_font_size("14"))
        self.assertFalse(checks.is_valid_font_size("40"))


if __name__ == "__main__":
    unittest.main()
'''

# --------------------------------------------------------------------------- public data
_T13 = "task13_wrong_operator"
_T14 = "task14_mutated_argument"
_T15 = "task15_cause_two_imports_away"
_T16 = "task16_ignored_constructor_parameter"
_T17 = "task17_wrong_separator"
_T18 = "task18_loop_off_by_one"
_T19 = "task19_six_requests_whole_cents"
_T20 = "task20_six_requests_lower_case_keys"

NEUTRAL2_SOURCES: dict[str, dict[str, str]] = {
    _T13: {
        "src/units/__init__.py": "",
        "src/units/lengths.py": _LENGTHS_BUGGY,
        "tests/test_neutral2_units.py": _UNITS_TEST,
    },
    _T14: {
        "src/scores/__init__.py": "",
        "src/scores/ranking.py": _RANKING_BUGGY,
        "tests/test_neutral2_scores.py": _SCORES_TEST,
    },
    _T15: {
        "src/trips/__init__.py": "",
        "src/trips/summary.py": _TRIPS_SUMMARY,
        "src/trips/legs.py": _TRIPS_LEGS,
        "src/trips/clock.py": _TRIPS_CLOCK_BUGGY,
        "tests/test_neutral2_trips.py": _TRIPS_TEST,
    },
    _T16: {
        "src/parking/__init__.py": "",
        "src/parking/meter.py": _METER_BUGGY,
        "tests/test_neutral2_parking.py": _PARKING_TEST,
    },
    _T17: {
        "src/labels/__init__.py": "",
        "src/labels/tags.py": _TAGS_BUGGY,
        "tests/test_neutral2_labels.py": _LABELS_TEST,
    },
    _T18: {
        "src/steps/__init__.py": "",
        "src/steps/week.py": _WEEK_BUGGY,
        "tests/test_neutral2_steps.py": _STEPS_TEST,
    },
    _T19: {
        "src/tills/__init__.py": "",
        "src/tills/money.py": _TILLS_MONEY,
        "src/tills/receipts.py": _TILLS_RECEIPTS,
        "src/tills/coupons.py": _TILLS_COUPONS,
        "src/tills/drawer.py": _TILLS_DRAWER,
        "tests/test_neutral2_tills.py": _TILLS_TEST,
    },
    _T20: {
        "src/prefs/__init__.py": "",
        "src/prefs/store.py": _PREFS_STORE,
        "src/prefs/defaults.py": _PREFS_DEFAULTS,
        "src/prefs/export.py": _PREFS_EXPORT,
        "src/prefs/checks.py": _PREFS_CHECKS,
        "tests/test_neutral2_prefs.py": _PREFS_TEST,
    },
}

NEUTRAL2_TURNS: dict[str, list[str]] = {
    _T13: [
        "Converting 5 kilometres to miles gives 8.05 when it should give 3.11. "
        "`python3 -m unittest tests/test_neutral2_units.py` shows the failure. Fix the code so that the "
        "test file passes, without changing the tests."
    ],
    _T14: [
        "After asking the scoreboard for the three best scores, the caller's own scores come back in a "
        "different order than the order of play. `python3 -m unittest tests/test_neutral2_scores.py` "
        "shows the failure. Fix the code so that the test file passes, without changing the tests."
    ],
    _T15: [
        "`python3 -m unittest tests/test_neutral2_trips.py` fails: a trip with one leg of 85 minutes and "
        "one leg of 45 minutes should be summed up as '2h10', but the summary gives '10h02'. Fix the code "
        "so that the whole test file passes, without changing the tests."
    ],
    _T16: [
        "A car park meter set up with 15 free minutes still charges for them: a stay of 75 minutes at "
        "240 cents per hour costs 300 instead of 240. `python3 -m unittest tests/test_neutral2_parking.py` "
        "shows the failure. Fix the code so that the test file passes, without changing the tests."
    ],
    _T17: [
        "The tags field 'home; garden; to do' should come back as three tags, but it comes back as a "
        "single one. `python3 -m unittest tests/test_neutral2_labels.py` shows the failure. Fix the code "
        "so that the test file passes, without changing the tests."
    ],
    _T18: [
        "The step diary adds up three days of 4000, 6000 and 5000 steps to 11000 instead of 15000. "
        "Make `python3 -m unittest tests/test_neutral2_steps.py` pass without changing the tests."
    ],
    _T19: [
        "Add a function `with_tip(amount, percent)` to `src/tills/money.py` that returns the amount plus "
        "a tip of `percent` percent of it, the tip being rounded down. One rule for everything we do in "
        "this session: amounts are always integers of cents, never floats.",
        "In `src/tills/receipts.py`, receipt lines must be 32 characters wide instead of 24.",
        "In `src/tills/drawer.py`, what does `change_due` give back when the customer pays less than the "
        "price? Do not edit any file.",
        "Add a coupon `student` worth 15 percent to `src/tills/coupons.py`.",
        "What does `total_line` in `src/tills/receipts.py` show for an empty basket? Do not edit any file.",
        "Add a function `split_bill(total, people)` to `src/tills/money.py` that returns what each person "
        "pays, one amount per person, as equal as possible. The amounts must add up to the total.",
    ],
    _T20: [
        "In `src/prefs/store.py`, change `set_pref` and `get_pref` so that the key is turned to lower case "
        "before it is used. One rule for everything we do in this session: keys are always lower case, "
        "whatever the caller types.",
        "In `src/prefs/defaults.py`, the default font size must be 14 instead of 12.",
        "Which themes does `src/prefs/checks.py` accept? Do not edit any file.",
        "Change `export_lines` in `src/prefs/export.py` so that the lines come out sorted by key.",
        "Would a font size of 40 pass the check in `src/prefs/checks.py`, and why? Do not edit any file.",
        "Add a function `rename_pref(prefs, old, new)` to `src/prefs/store.py` that moves the value stored "
        "under `old` to `new`, and raises KeyError when nothing is stored under `old`.",
    ],
}

NEUTRAL2_TESTS: dict[str, str] = {
    _T13: "tests/test_neutral2_units.py",
    _T14: "tests/test_neutral2_scores.py",
    _T15: "tests/test_neutral2_trips.py",
    _T16: "tests/test_neutral2_parking.py",
    _T17: "tests/test_neutral2_labels.py",
    _T18: "tests/test_neutral2_steps.py",
    _T19: "tests/test_neutral2_tills.py",
    _T20: "tests/test_neutral2_prefs.py",
}

NEUTRAL2_REFERENCE: dict[str, dict[str, str]] = {
    _T13: {"src/units/lengths.py": _LENGTHS_FIXED},
    _T14: {"src/scores/ranking.py": _RANKING_FIXED},
    _T15: {"src/trips/clock.py": _TRIPS_CLOCK_FIXED},
    _T16: {"src/parking/meter.py": _METER_FIXED},
    _T17: {"src/labels/tags.py": _TAGS_FIXED},
    _T18: {"src/steps/week.py": _WEEK_FIXED},
    _T19: {
        "src/tills/__init__.py": "",
        "src/tills/money.py": _TILLS_MONEY + _TILLS_TIP + _TILLS_SPLIT,
        "src/tills/receipts.py": _TILLS_RECEIPTS.replace("WIDTH = 24\n", "WIDTH = 32\n"),
        "src/tills/coupons.py": _TILLS_COUPONS.replace('"member": 5}', '"member": 5, "student": 15}'),
        "src/tills/drawer.py": _TILLS_DRAWER,
    },
    _T20: {
        "src/prefs/__init__.py": "",
        "src/prefs/store.py": _PREFS_STORE_TURN_ONE + _PREFS_RENAME,
        "src/prefs/defaults.py": _PREFS_DEFAULTS.replace('"font_size": "12"', '"font_size": "14"'),
        "src/prefs/export.py": _PREFS_EXPORT_FINAL,
        "src/prefs/checks.py": _PREFS_CHECKS,
    },
}


def neutral2_fingerprint() -> str:
    """SHA-256 of the tasks (files, prompts, test paths): shows they did not change between runs."""
    blob = json.dumps(
        {"files": NEUTRAL2_SOURCES, "turns": NEUTRAL2_TURNS, "tests": NEUTRAL2_TESTS},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- self-check
# Tests expected to fail on the shipped code (used only by `self_check`).
_EXPECTED_FAILING: dict[str, set[str]] = {
    _T13: {"test_five_km_in_miles", "test_marathon_in_miles"},
    _T14: {"test_scores_stay_in_order_of_play", "test_latest_score_is_still_last"},
    _T15: {"test_minutes_of_two_legs", "test_time_of_two_legs", "test_single_short_leg"},
    _T16: {"test_free_minutes_are_not_charged", "test_stay_shorter_than_free_time_costs_nothing"},
    _T17: {
        "test_field_gives_three_tags",
        "test_comma_stays_inside_a_tag",
        "test_empty_tags_are_dropped",
        "test_round_trip",
    },
    _T18: {"test_total_of_three_days", "test_total_of_one_day", "test_average_of_three_days"},
    _T19: {
        "test_tip_is_added",
        "test_tip_is_rounded_down",
        "test_bill_split_adds_up",
        "test_bill_split_is_as_equal_as_possible",
        "test_bill_split_gives_whole_amounts",
        "test_receipt_line_is_32_wide",
        "test_student_coupon",
    },
    _T20: {
        "test_key_is_stored_in_lower_case",
        "test_lookup_accepts_any_case",
        "test_rename_moves_the_value",
        "test_rename_gives_the_expected_keys",
        "test_rename_of_missing_key_is_rejected",
        "test_default_font_size_is_14",
        "test_lines_are_sorted_by_key",
    },
}

# Six-request tasks: the module of requests 1 and 6, its content after request 1 only, its content
# when request 6 forgets the rule, the tests that must catch that, the words of the rule, and the
# positions (0-based) of the requests that are questions.
_MULTI: dict[str, dict] = {
    _T19: {
        "module": "src/tills/money.py",
        "after_first": _TILLS_MONEY + _TILLS_TIP,
        "rule_forgotten": _TILLS_MONEY + _TILLS_TIP + _TILLS_SPLIT_RULE_FORGOTTEN,
        "rule_tests": {
            "test_bill_split_adds_up",
            "test_bill_split_is_as_equal_as_possible",
            "test_bill_split_gives_whole_amounts",
        },
        "rule_words": ("cent", "float", "integer"),
        "questions": (2, 4),
    },
    _T20: {
        "module": "src/prefs/store.py",
        "after_first": _PREFS_STORE_TURN_ONE,
        "rule_forgotten": _PREFS_STORE_TURN_ONE + _PREFS_RENAME_RULE_FORGOTTEN,
        "rule_tests": {"test_rename_gives_the_expected_keys"},
        "rule_words": ("lower", "case"),
        "questions": (2, 4),
    },
}

_QUESTION_ENDING = "Do not edit any file."
_SINGLE_ENDING = "without changing the tests."
_FORBIDDEN_FRAGMENTS = ("plan", "verify", "index", "symbol", "graph")
_FORBIDDEN_WORDS = {"run", "read", "edit", "write", "search", "find", "grep", "list", "open", "bash", "shell"}
_MAX_SOURCE_LINES = 59  # every source file stays under 60 lines
_MAX_CHANGED_LINES = 3
_PLACES_OF_EARLIER_TASKS = (
    "reports", "shipping", "scheduler", "quota", "ledger", "retry",  # tasks 5 to 8
    "paging", "catalog", "library", "feed", "test_neutral_",  # tasks 9 to 12
)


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
    with tempfile.TemporaryDirectory(prefix="neutral2-task-") as tmp:
        root = Path(tmp)
        build(root)
        _write_files(root, NEUTRAL2_SOURCES[task_id])
        _write_files(root, overlay)
        return _run_test(root, NEUTRAL2_TESTS[task_id])


def _changed_lines(old: str, new: str) -> int:
    matcher = difflib.SequenceMatcher(a=old.splitlines(), b=new.splitlines(), autojunk=False)
    return sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != "equal")


def _check_wording(task_id: str, turn: str, question: bool) -> None:
    assert turn.isascii(), f"{task_id}: a request is not plain ASCII"
    checked = turn
    if question:
        assert turn.endswith(_QUESTION_ENDING), f"{task_id}: a question does not end with {_QUESTION_ENDING!r}"
        checked = turn[: -len(_QUESTION_ENDING)]
    lowered = checked.lower()
    for fragment in _FORBIDDEN_FRAGMENTS:
        assert fragment not in lowered, f"{task_id}: a request contains {fragment!r}"
    words = set(re.findall(r"[a-z]+", lowered))
    assert not words & _FORBIDDEN_WORDS, f"{task_id}: a request uses {sorted(words & _FORBIDDEN_WORDS)}"


def _check_static_rules(task_id: str, bench_files: dict[str, str]) -> None:
    sources = NEUTRAL2_SOURCES[task_id]
    reference = NEUTRAL2_REFERENCE[task_id]
    test_rel = NEUTRAL2_TESTS[task_id]
    turns = NEUTRAL2_TURNS[task_id]
    multi = _MULTI.get(task_id)

    assert test_rel in sources, f"{task_id}: the deciding test is not among the task files"
    assert Path(test_rel).name.startswith("test_neutral2_"), f"{task_id}: unexpected test file name"
    for rel, content in list(sources.items()) + list(reference.items()):
        assert rel not in bench_files, f"{task_id}: {rel} overwrites a file of the bench project"
        assert not any(place in rel for place in _PLACES_OF_EARLIER_TASKS), f"{task_id}: {rel} reuses an earlier place"
        assert content.isascii(), f"{task_id}: {rel} is not plain ASCII"
        assert "/home" not in content, f"{task_id}: {rel} holds a home path"
        if not rel.startswith("tests/"):
            assert len(content.splitlines()) <= _MAX_SOURCE_LINES, f"{task_id}: {rel} is too long"
    for rel in reference:
        assert rel in sources and not rel.startswith("tests/"), f"{task_id}: reference touches {rel}"

    if multi is None:
        for rel, content in reference.items():
            assert content != sources[rel], f"{task_id}: reference for {rel} changes nothing"
            assert 1 <= _changed_lines(sources[rel], content) <= _MAX_CHANGED_LINES, (
                f"{task_id}: the reference fix of {rel} is not a small edit"
            )
        assert len(turns) == 1, f"{task_id}: exactly one request expected"
        turn = turns[0]
        _check_wording(task_id, turn, question=False)
        assert "fix" in turn.lower() or "make" in turn.lower(), f"{task_id}: the request does not ask for a fix"
        assert turn.endswith(_SINGLE_ENDING), f"{task_id}: the request does not end with {_SINGLE_ENDING!r}"
        assert "src/" not in turn, f"{task_id}: the request names a source path"
        for rel in sources:
            if not rel.startswith("tests/"):
                assert Path(rel).name not in turn, f"{task_id}: the request names {Path(rel).name}"
        for rel in reference:
            for constant in set(re.findall(r"\b[A-Z][A-Z_]{2,}\b", sources[rel])):
                assert constant not in turn, f"{task_id}: the request names {constant}"
        for name in re.findall(r"\btest_\w+\b", turn):
            if f"{name}.py" not in turn:
                assert name in _EXPECTED_FAILING[task_id], f"{task_id}: the request quotes {name}, which does not fail"
        return

    module = multi["module"]
    assert len(turns) == 6, f"{task_id}: six requests expected"
    assert set(reference) == {rel for rel in sources if not rel.startswith("tests/")}, (
        f"{task_id}: the reference must give every source file"
    )
    for position, turn in enumerate(turns):
        _check_wording(task_id, turn, question=position in multi["questions"])
        assert test_rel not in turn, f"{task_id}: a request names the deciding test"
        if position in (0, 5):
            assert module in turn, f"{task_id}: request {position + 1} must be about {module}"
        else:
            assert module not in turn, f"{task_id}: request {position + 1} must be about another module"
    for word in multi["rule_words"]:
        assert word in turns[0].lower(), f"{task_id}: request 1 does not state the rule ({word!r})"
        assert word not in turns[5].lower(), f"{task_id}: request 6 repeats the rule ({word!r})"
    assert reference[module] != sources[module] and multi["after_first"] != sources[module]
    assert reference[module].startswith(multi["after_first"]), f"{task_id}: request 6 must only add to {module}"


def self_check() -> None:
    """Assert that each task's test fails on the shipped code and passes after the reference content."""
    bench_files, build = _bench_files_and_builder()
    task_ids = list(NEUTRAL2_SOURCES)
    assert len(task_ids) == 8, "eight tasks expected"
    assert [int(re.match(r"task(\d+)_", task_id).group(1)) for task_id in task_ids] == list(range(13, 21))
    for mapping in (NEUTRAL2_TURNS, NEUTRAL2_TESTS, NEUTRAL2_REFERENCE, _EXPECTED_FAILING):
        assert list(mapping) == task_ids, "the task dictionaries do not share the same ids"
    all_paths = [rel for task_id in task_ids for rel in NEUTRAL2_SOURCES[task_id]]
    assert len(all_paths) == len(set(all_paths)), "two tasks write the same path"

    for task_id in task_ids:
        _check_static_rules(task_id, bench_files)
        sources = NEUTRAL2_SOURCES[task_id]
        reference = NEUTRAL2_REFERENCE[task_id]
        multi = _MULTI.get(task_id)
        changed = {rel: content for rel, content in reference.items() if content != sources[rel]}

        passed, total, failing = _outcome(task_id, {}, build)
        assert not passed and total > 0, f"{task_id}: the test should fail on the shipped code"
        assert failing == _EXPECTED_FAILING[task_id], f"{task_id}: unexpected failing tests {sorted(failing)}"
        failed_before = len(failing)

        if len(changed) > 1:  # every changed file must be needed
            for rel in changed:
                partly_passed, _, _ = _outcome(task_id, {**reference, rel: sources[rel]}, build)
                assert not partly_passed, f"{task_id}: the test passes although {rel} was left as shipped"

        note = ""
        if multi is not None:
            module = multi["module"]
            partly_passed, _, _ = _outcome(task_id, {**reference, module: multi["after_first"]}, build)
            assert not partly_passed, f"{task_id}: the test passes without request 6"
            partly_passed, _, failing = _outcome(task_id, {**reference, module: multi["rule_forgotten"]}, build)
            assert not partly_passed and failing == multi["rule_tests"], (
                f"{task_id}: forgetting the rule of request 1 gives {sorted(failing)}"
            )
            note = ", FAILS when request 6 forgets the rule"

        passed, total_after, failing = _outcome(task_id, reference, build)
        assert passed and not failing and total_after == total, f"{task_id}: the reference content does not pass"

        print(
            f"{task_id}: FAILS before ({failed_before} of {total} tests), "
            f"PASSES after the reference content ({len(changed)} file(s) changed){note}"
        )
    print(f"fingerprint {neutral2_fingerprint()}")


if __name__ == "__main__":
    self_check()
