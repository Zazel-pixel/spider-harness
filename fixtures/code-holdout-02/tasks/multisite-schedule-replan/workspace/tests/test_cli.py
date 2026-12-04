import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from field_schedule.cli import main


class CommandLineTests(unittest.TestCase):
    def test_opening_plan_runs_at_regular_entry_point(self):
        with TemporaryDirectory() as folder:
            plan = Path(folder) / "plan.csv"
            delta = Path(folder) / "delta.json"
            code = main(["--sites", "examples/sites.csv", "--events", "examples/day-start.jsonl",
                         "--previous", "examples/empty-plan.csv", "--as-of", "2028-07-14T08:00:00Z",
                         "--plan", str(plan), "--delta", str(delta)])
            self.assertEqual(code, 0)
            with plan.open(newline="") as stream:
                self.assertEqual([row["job"] for row in csv.DictReader(stream)], ["PUMP-1", "VALVE-4"])
            self.assertEqual(json.loads(delta.read_text())["added"], ["PUMP-1", "VALVE-4"])
