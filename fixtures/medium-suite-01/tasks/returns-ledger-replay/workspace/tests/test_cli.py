from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import unittest

from returns_ledger.interface.cli import main

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class CLITests(unittest.TestCase):
    def test_accepts_a_catalog_and_batch_files(self):
        out = io.StringIO()
        with redirect_stdout(out):
            status = main(["--orders", str(EXAMPLES / "orders.csv"), "--events",
                           str(EXAMPLES / "intake.jsonl"), "--compact"])
        self.assertEqual(status, 0)
        data = json.loads(out.getvalue())
        self.assertEqual([row["return_id"] for row in data["latest"]], ["R-10", "R-18"])
        self.assertEqual(data["stock"][0]["units"], 5)

    def test_missing_batch_exits_without_a_partial_report(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = main(["--orders", str(EXAMPLES / "orders.csv"), "--events",
                           str(EXAMPLES / "intake.jsonl"), "--events", str(EXAMPLES / "no-file.jsonl")])
        self.assertEqual((status, out.getvalue()), (2, ""))
        self.assertIn("no-file.jsonl", err.getvalue())
