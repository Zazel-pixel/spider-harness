"""Quatre tâches plus difficiles (cause cachée, plusieurs fichiers), même format que neutral_tasks.

HARD_SOURCES[t] = fichiers posés sur le projet de banc ; HARD_TURNS[t] = [consigne] ;
HARD_TESTS[t] = fichier de test ; HARD_REFERENCE[t] = correction de référence (contrôle seulement).
"""

_CACHE = '''\
_SEEN = {}


def cached(key, compute):
    if key not in _SEEN:
        _SEEN[key] = compute()
    return _SEEN[key]
'''
_RATES = '''\
RATES = {"EUR": 1.0, "USD": 1.08, "GBP": 0.86}
BASE = {"lamp": 4000, "desk": 15000}
'''
_PRICE_BUGGY = '''\
from src.shop.cache import cached
from src.shop.rates import BASE, RATES


def price_cents(item: str, currency: str) -> int:
    return cached(item, lambda: round(BASE[item] * RATES[currency]))
'''
_PRICE_FIXED = _PRICE_BUGGY.replace("cached(item,", "cached((item, currency),")
_PRICE_TEST = '''\
import unittest

from src.shop.price import price_cents


class TestPrice(unittest.TestCase):
    def test_same_item_two_currencies(self):
        self.assertEqual(price_cents("lamp", "EUR"), 4000)
        self.assertEqual(price_cents("lamp", "USD"), 4320)
        self.assertEqual(price_cents("lamp", "GBP"), 3440)

    def test_other_item(self):
        self.assertEqual(price_cents("desk", "USD"), 16200)
'''

_RANK_BUGGY = '''\
def ranking(scores: dict[str, int]) -> list[str]:
    """Best score first; equal scores in alphabetical order."""
    pairs = sorted(((score, name) for name, score in scores.items()), reverse=True)
    return [name for _, name in pairs]
'''
_RANK_FIXED = _RANK_BUGGY.replace(
    "pairs = sorted(((score, name) for name, score in scores.items()), reverse=True)",
    "pairs = sorted(((-score, name) for name, score in scores.items()))")
_PODIUM = '''\
from src.league.rank import ranking


def podium(scores: dict[str, int]) -> list[str]:
    return ranking(scores)[:3]
'''
_RANK_TEST = '''\
import unittest

from src.league.podium import podium


class TestPodium(unittest.TestCase):
    def test_ties_alphabetical(self):
        scores = {"zoe": 9, "adam": 9, "lea": 7, "bob": 9}
        self.assertEqual(podium(scores), ["adam", "bob", "zoe"])

    def test_plain(self):
        self.assertEqual(podium({"a": 1, "b": 3, "c": 2}), ["b", "c", "a"])
'''

_SPLIT_BUGGY = '''\
def split(total_cents: int, weights: list[int]) -> list[int]:
    """Split a total by weights; the parts must add up to the total exactly."""
    whole = sum(weights)
    return [round(total_cents * w / whole) for w in weights]
'''
_SPLIT_FIXED = '''\
def split(total_cents: int, weights: list[int]) -> list[int]:
    """Split a total by weights; the parts must add up to the total exactly."""
    whole = sum(weights)
    parts = [total_cents * w // whole for w in weights]
    rest = total_cents - sum(parts)
    order = sorted(range(len(weights)), key=lambda i: (-(total_cents * weights[i] % whole), i))
    for i in order[:rest]:
        parts[i] += 1
    return parts
'''
_INVOICE = '''\
from src.billing.split import split


def shares(total_cents: int, people: dict[str, int]) -> dict[str, int]:
    names = list(people)
    return dict(zip(names, split(total_cents, [people[n] for n in names])))
'''
_SPLIT_TEST = '''\
import unittest

from src.billing.invoice import shares


class TestShares(unittest.TestCase):
    def test_sum_is_exact(self):
        for total in (100, 101, 1000, 999, 7):
            got = shares(total, {"a": 1, "b": 1, "c": 1})
            self.assertEqual(sum(got.values()), total, total)

    def test_largest_remainder_first(self):
        self.assertEqual(shares(100, {"a": 1, "b": 1, "c": 1}), {"a": 34, "b": 33, "c": 33})
        self.assertEqual(shares(10, {"a": 1, "b": 2}), {"a": 3, "b": 7})
'''

_SLOTS_BUGGY = '''\
def overlaps(a: tuple[int, int], b: tuple[int, int]) -> bool:
    """Half-open intervals [start, end): touching intervals do not overlap."""
    return a[0] <= b[1] and b[0] <= a[1]
'''
_SLOTS_FIXED = _SLOTS_BUGGY.replace("a[0] <= b[1] and b[0] <= a[1]", "a[0] < b[1] and b[0] < a[1]")
_AGENDA = '''\
from src.rooms.slots import overlaps


def free(booked: list[tuple[int, int]], wanted: tuple[int, int]) -> bool:
    return not any(overlaps(slot, wanted) for slot in booked)


def first_free(booked: list[tuple[int, int]], length: int, day_end: int) -> int | None:
    start = 0
    while start + length <= day_end:
        if free(booked, (start, start + length)):
            return start
        start += 1
    return None
'''
_AGENDA_TEST = '''\
import unittest

from src.rooms.agenda import first_free, free


class TestAgenda(unittest.TestCase):
    def test_back_to_back(self):
        self.assertTrue(free([(9, 10)], (10, 11)))
        self.assertFalse(free([(9, 11)], (10, 12)))

    def test_first_free(self):
        self.assertEqual(first_free([(0, 2), (3, 5)], 1, 8), 2)
        self.assertEqual(first_free([(0, 8)], 1, 8), None)
'''

HARD_SOURCES = {
    "hard1_cache_key": {"src/shop/__init__.py": "", "src/shop/cache.py": _CACHE, "src/shop/rates.py": _RATES,
                        "src/shop/price.py": _PRICE_BUGGY, "tests/test_hard_shop.py": _PRICE_TEST},
    "hard2_tie_order": {"src/league/__init__.py": "", "src/league/rank.py": _RANK_BUGGY,
                        "src/league/podium.py": _PODIUM, "tests/test_hard_league.py": _RANK_TEST},
    "hard3_exact_split": {"src/billing/__init__.py": "", "src/billing/split.py": _SPLIT_BUGGY,
                          "src/billing/invoice.py": _INVOICE, "tests/test_hard_billing.py": _SPLIT_TEST},
    "hard4_half_open": {"src/rooms/__init__.py": "", "src/rooms/slots.py": _SLOTS_BUGGY,
                        "src/rooms/agenda.py": _AGENDA, "tests/test_hard_rooms.py": _AGENDA_TEST},
}
HARD_TURNS = {
    "hard1_cache_key": ["`python3 -m unittest tests/test_hard_shop.py` fails: prices in USD and GBP come out "
                        "wrong. Fix the code so the whole test file passes, without changing the tests."],
    "hard2_tie_order": ["The league podium lists tied players in the wrong order. Make "
                        "`python3 -m unittest tests/test_hard_league.py` pass without changing the tests."],
    "hard3_exact_split": ["Invoice shares sometimes do not add up to the invoice total. Make "
                          "`python3 -m unittest tests/test_hard_billing.py` pass without changing the tests."],
    "hard4_half_open": ["Room booking refuses a slot that starts exactly when another ends. Make "
                        "`python3 -m unittest tests/test_hard_rooms.py` pass without changing the tests."],
}
HARD_TESTS = {t: next(p for p in f if p.startswith("tests/")) for t, f in HARD_SOURCES.items()}
HARD_REFERENCE = {
    "hard1_cache_key": {"src/shop/price.py": _PRICE_FIXED},
    "hard2_tie_order": {"src/league/rank.py": _RANK_FIXED},
    "hard3_exact_split": {"src/billing/split.py": _SPLIT_FIXED},
    "hard4_half_open": {"src/rooms/slots.py": _SLOTS_FIXED},
}
