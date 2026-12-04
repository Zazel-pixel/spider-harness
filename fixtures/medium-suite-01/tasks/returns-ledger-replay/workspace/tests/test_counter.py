import unittest

from returns_ledger.projection.counters import add


class CounterTests(unittest.TestCase):
    def test_last_adjustment_removes_a_zero_bucket(self):
        claims = {}
        key = ("order", "line")
        self.assertEqual(add(claims, key, 3), 3)
        self.assertEqual(add(claims, key, -3), 0)
        self.assertNotIn(key, claims)
