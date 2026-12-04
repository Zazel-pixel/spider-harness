from pathlib import Path
import unittest

from field_schedule.cutoff import utc_stamp
from field_schedule.data.events import load_events
from field_schedule.data.sites import load_sites
from field_schedule.planning.revisions import active_events


class RevisionStreamTests(unittest.TestCase):
    def test_cancelled_latest_revision_removes_job(self):
        sites = load_sites(Path("examples/sites.csv"))
        events = tuple(load_events(Path("examples/cancellation.jsonl"), sites))
        self.assertFalse(active_events(events, utc_stamp("2028-07-14T09:00:00Z")))

    def test_cutoff_before_known_cancellation_keeps_previous_booking(self):
        sites = load_sites(Path("examples/sites.csv"))
        events = tuple(load_events(Path("examples/cancellation.jsonl"), sites))
        result = active_events(events, utc_stamp("2028-07-14T08:00:00Z"))
        self.assertEqual([event.revision for event in result], [1])
