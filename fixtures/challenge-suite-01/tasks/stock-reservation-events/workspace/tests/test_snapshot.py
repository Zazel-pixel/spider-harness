import unittest
from helpers import hold, sample_book


class SnapshotTests(unittest.TestCase):
    def test_snapshot_is_detached(self):
        book = sample_book()
        book.apply_batch([hold()])
        snapshot = book.snapshot()
        snapshot["stock"][0]["reserved"] = -1
        self.assertEqual(book.snapshot()["stock"][0]["reserved"], 2)
