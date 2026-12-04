from contextlib import redirect_stdout
from io import StringIO
import json
import unittest

from stock_reservations.cli import main


class CliTests(unittest.TestCase):
    def test_example_feed(self):
        stream = StringIO()
        with redirect_stdout(stream):
            self.assertEqual(main(["examples/opening.csv", "examples/basic.jsonl"]), 0)
        self.assertEqual(json.loads(stream.getvalue())["counts"]["applied"], 2)
