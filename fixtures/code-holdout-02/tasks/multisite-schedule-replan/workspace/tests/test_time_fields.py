from datetime import timezone
import unittest

from field_schedule.cutoff import format_utc, local_minute, utc_stamp
from field_schedule.errors import ScheduleError


class TimeFieldTests(unittest.TestCase):
    def test_utc_stamp_round_trips(self):
        literal = "2028-07-14T08:00:00Z"
        timestamp = utc_stamp(literal)
        self.assertEqual(timestamp.tzinfo, timezone.utc)
        self.assertEqual(format_utc(timestamp), literal)

    def test_local_minute_rejects_offset_or_invalid_calendar_date(self):
        for invalid in ("2028-07-14T09:00+02:00", "2028-09-31T14:00"):
            with self.subTest(invalid=invalid), self.assertRaises(ScheduleError):
                local_minute(invalid)
