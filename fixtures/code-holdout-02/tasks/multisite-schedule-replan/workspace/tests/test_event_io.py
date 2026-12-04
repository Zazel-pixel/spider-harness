import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from field_schedule.data.events import load_events, read_event
from field_schedule.data.sites import load_sites
from field_schedule.errors import ScheduleError


class EventInputTests(unittest.TestCase):
    def setUp(self):
        self.sites = load_sites(Path("examples/sites.csv"))

    def test_documented_shape(self):
        events = list(load_events(Path("examples/day-start.jsonl"), self.sites))
        self.assertEqual([event.job for event in events], ["PUMP-1", "VALVE-4"])
        self.assertEqual(events[0].minutes, 60)

    def test_boolean_is_not_a_crew_count(self):
        item = json.loads(Path("examples/day-start.jsonl").read_text().splitlines()[0])
        item["crew"] = True
        with self.assertRaises(ScheduleError):
            read_event(item, self.sites)

    def test_duplicate_json_key_is_invalid(self):
        first = Path("examples/day-start.jsonl").read_text().splitlines()[0]
        with TemporaryDirectory() as name:
            path = Path(name) / "list.jsonl"
            path.write_text(first.replace('"revision":1', '"revision":1,"revision":1') + "\n")
            with self.assertRaises(ScheduleError):
                list(load_events(path, self.sites))
