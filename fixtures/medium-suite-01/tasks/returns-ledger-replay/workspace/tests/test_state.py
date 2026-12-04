import unittest

from returns_ledger.runtime.state import LedgerState


class StateTests(unittest.TestCase):
    def test_transaction_checkpoint_copies_mutable_indexes(self):
        origin = LedgerState({"R0": "stored"}, {("O", "A"): 7}, {("W", "S", "restock"): 7})
        checkpoint = origin.fork()
        checkpoint.latest.clear()
        checkpoint.claims.clear()
        checkpoint.stock.clear()
        self.assertEqual(len(origin.latest), 1)
        self.assertEqual(len(origin.claims), 1)
        self.assertEqual(len(origin.stock), 1)
