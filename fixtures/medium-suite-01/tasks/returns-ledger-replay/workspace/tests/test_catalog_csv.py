import io
import unittest

from returns_ledger import InputError
from returns_ledger.interface.catalog_csv import read_order_lines


class CatalogCSVTests(unittest.TestCase):
    def test_header_order_does_not_change_the_mapping(self):
        result = list(read_order_lines(io.StringIO("sku,units,order_id,line_id\nP1,12,A1,L2\n")))
        self.assertEqual(result, [{"order_id": "A1", "line_id": "L2", "sku": "P1", "units": 12}])

    def test_incomplete_row_is_rejected(self):
        with self.assertRaisesRegex(InputError, "line 2"):
            list(read_order_lines(io.StringIO("sku,units,order_id,line_id\nP1,12,A1\n")))
