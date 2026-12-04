import io
import unittest

from returns_ledger import InputError
from returns_ledger.interface.receipt_jsonl import read_receipts


class ReceiptJSONLTests(unittest.TestCase):
    def test_blank_lines_keep_physical_error_positions(self):
        events = read_receipts(io.StringIO('{"revision":7}\n\n{"revision":4}\nunclosed{\n'))
        self.assertEqual(next(events), {"revision": 7})
        self.assertEqual(next(events), {"revision": 4})
        with self.assertRaisesRegex(InputError, "line 4"):
            next(events)
