import json
from pathlib import Path
import unittest

from field_schedule.cutoff import utc_stamp
from field_schedule.data.previous import load_previous
from field_schedule.reports.delta import render_delta
from field_schedule.reports.plan import FIELDS, render_plan


class ReportFormatTests(unittest.TestCase):
    def test_csv_has_fixed_header_and_job_order(self):
        previous = load_previous(Path("examples/previous-plan.csv"))
        output = render_plan(reversed(tuple(previous.values()))).splitlines()
        self.assertEqual(output[0], ",".join(FIELDS))
        self.assertTrue(output[1].startswith("PUMP-1,"))
        self.assertTrue(output[2].startswith("VALVE-4,"))

    def test_delta_preserves_unchanged_and_unused_sites(self):
        previous = load_previous(Path("examples/previous-plan.csv"))
        cutoff = utc_stamp("2028-07-14T08:00:00Z")
        delta = json.loads(render_delta(previous, previous.values(), cutoff, {"PAR": 2, "RST": 0}))
        self.assertEqual(delta["unchanged"], ["PUMP-1", "VALVE-4"])
        self.assertEqual(delta["site_peak"]["RST"], 0)
