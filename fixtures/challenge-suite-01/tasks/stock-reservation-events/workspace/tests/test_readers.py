from io import StringIO
import unittest

from stock_reservations.formats.csv_stock import read_stock
from stock_reservations.formats.jsonl import read_events


class ReaderTests(unittest.TestCase):
    def test_csv_units_are_integers(self):
        self.assertEqual(list(read_stock(StringIO("warehouse,sku,on_hand\nA,B,3\n"))),
                         [{"warehouse": "A", "sku": "B", "on_hand": 3}])

    def test_event_reader_skips_empty_lines(self):
        self.assertEqual(list(read_events(StringIO('\n{"event_id":"A"}\n'))), [{"event_id": "A"}])
