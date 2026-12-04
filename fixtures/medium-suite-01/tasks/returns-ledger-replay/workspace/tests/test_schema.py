import unittest

from returns_ledger import InputError
from returns_ledger.core.validation import receipt


class ReceiptSchemaTests(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "return_id": "R-1", "order_id": "O-3", "line_id": "10", "revision": 8,
            "status": "accepted", "units": 2, "warehouse": "WEST", "disposition": "restock",
        }

    def test_identity_and_units_are_preserved(self):
        record = receipt(self.payload)
        self.assertEqual((record.order_key, record.units, record.revision), (("O-3", "10"), 2, 8))

    def test_json_booleans_are_not_integer_quantities(self):
        self.payload["units"] = True
        with self.assertRaises(InputError):
            receipt(self.payload)

    def test_additional_fields_are_rejected(self):
        self.payload["sku"] = "SKU-1"
        with self.assertRaises(InputError):
            receipt(self.payload)
