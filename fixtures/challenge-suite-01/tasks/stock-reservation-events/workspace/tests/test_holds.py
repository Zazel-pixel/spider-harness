import unittest
from helpers import hold, sample_book


class HoldTests(unittest.TestCase):
    def test_new_hold_reserves_units(self):
        book = sample_book()
        self.assertEqual(book.apply_batch([hold()]), {"applied": 1, "duplicates": 0, "stale": 0})
        self.assertEqual(book.snapshot()["stock"][0]["available"], 5)

    def test_repeat_is_idempotent(self):
        book = sample_book()
        book.apply_batch([hold()])
        before = book.snapshot()
        self.assertEqual(book.apply_batch([hold()])["duplicates"], 1)
        self.assertEqual(book.snapshot(), before)
