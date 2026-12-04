import unittest

from returns_ledger.reporting.orders import order_totals
from returns_ledger.reporting.status import status_totals
from returns_ledger.reporting.warehouse import warehouse_totals


class ReportingTests(unittest.TestCase):
    def test_operator_views_use_their_own_grouping(self):
        data = {
            "latest": [{"status": "cancelled"}, {"status": "accepted"}, {"status": "accepted"}],
            "claims": [{"order_id": "O1", "units": 3}, {"order_id": "O1", "units": 1}],
            "stock": [
                {"warehouse": "W3", "disposition": "quarantine", "units": 3},
                {"warehouse": "W1", "disposition": "restock", "units": 1},
                {"warehouse": "W3", "disposition": "restock", "units": 4},
            ],
        }
        self.assertEqual(order_totals(data), [{"order_id": "O1", "units": 4}])
        self.assertEqual(status_totals(data), {"accepted": 2, "pending": 0, "cancelled": 1})
        self.assertEqual(warehouse_totals(data), [
            {"warehouse": "W1", "restock": 1, "quarantine": 0},
            {"warehouse": "W3", "restock": 4, "quarantine": 3},
        ])
