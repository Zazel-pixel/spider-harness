import unittest
from helpers import hold, sample_book
from stock_reservations import StockError


class InputTests(unittest.TestCase):
    def test_boolean_quantity_is_invalid(self):
        book = sample_book()
        with self.assertRaises(StockError) as raised:
            book.apply_batch([hold(quantity=True)])
        self.assertEqual(raised.exception.code, "invalid")
