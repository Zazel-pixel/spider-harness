import io
import unittest

from returns_ledger.interface.output import write_report


class WriterTests(unittest.TestCase):
    def test_compact_mode_only_changes_json_whitespace(self):
        output = io.StringIO()
        write_report({"stock": [], "latest": [], "claims": []}, output, compact=True)
        self.assertEqual(output.getvalue(), '{"claims":[],"latest":[],"stock":[]}\n')
