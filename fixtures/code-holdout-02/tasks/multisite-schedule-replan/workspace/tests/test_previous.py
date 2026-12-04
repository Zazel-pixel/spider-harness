from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from field_schedule.data.previous import load_previous
from field_schedule.errors import ScheduleError


class PreviousPlanTests(unittest.TestCase):
    def test_loads_documented_report_header(self):
        previous = load_previous(Path("examples/previous-plan.csv"))
        self.assertEqual(set(previous), {"PUMP-1", "VALVE-4"})
        self.assertEqual(previous["VALVE-4"].crew, 3)

    def test_duplicate_item_is_invalid(self):
        records = Path("examples/previous-plan.csv").read_text().splitlines()
        with TemporaryDirectory() as folder:
            previous = Path(folder) / "previous.csv"
            previous.write_text("\n".join([*records, records[-1]]) + "\n")
            with self.assertRaises(ScheduleError):
                load_previous(previous)
