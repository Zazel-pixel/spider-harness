import unittest
from helpers import hold, sample_book


class ReleaseTests(unittest.TestCase):
    def test_release_removes_held_units(self):
        book = sample_book()
        book.apply_batch([hold()])
        book.apply_batch([{"event_id": "E2", "reservation": "R1", "revision": 2, "action": "release"}])
        self.assertEqual(book.snapshot()["stock"][0]["reserved"], 0)
        self.assertEqual(book.snapshot()["reservations"][0]["status"], "released")
