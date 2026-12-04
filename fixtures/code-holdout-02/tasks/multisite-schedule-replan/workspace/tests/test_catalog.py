from datetime import date
from pathlib import Path
import unittest

from field_schedule.data.sites import load_sites


class CatalogTests(unittest.TestCase):
    def test_reads_pipe_separated_local_closures(self):
        catalog = load_sites(Path("examples/sites.csv"))
        self.assertEqual(catalog["PAR"].closed, {date(2028, 7, 15), date(2028, 12, 25)})
        self.assertEqual(catalog["NYC"].zone.key, "America/New_York")
        self.assertEqual(catalog["RST"].capacity, 3)
