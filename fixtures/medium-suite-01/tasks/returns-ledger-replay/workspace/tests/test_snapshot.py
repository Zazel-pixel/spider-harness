import unittest

from returns_ledger import ReturnLedger


class SnapshotTests(unittest.TestCase):
    def test_empty_snapshot_has_three_independent_lists(self):
        ledger = ReturnLedger([])
        data = ledger.snapshot()
        self.assertEqual(data, {"latest": [], "claims": [], "stock": []})
        data["claims"].append({"units": 2})
        self.assertEqual(ledger.snapshot()["claims"], [])
