import unittest

from returns_ledger import InputError, UnknownOrderLine
from returns_ledger.core.catalog import OrderCatalog


class OrderCatalogTests(unittest.TestCase):
    def test_each_purchased_line_has_an_independent_capacity(self):
        first = {"order_id": "O1", "line_id": "A", "sku": "S1", "units": 7}
        catalog = OrderCatalog([first, {**first, "line_id": "B", "units": 12}])
        self.assertEqual(catalog.get(("O1", "B")).units, 12)
        with self.assertRaises(UnknownOrderLine):
            catalog.get(("O2", "B"))

    def test_duplicate_order_line_is_invalid(self):
        row = {"order_id": "O1", "line_id": "A", "sku": "S1", "units": 7}
        with self.assertRaises(InputError):
            OrderCatalog([row, {**row, "sku": "S2"}])
