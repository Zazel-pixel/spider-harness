import unittest

from catalogue import Catalog
from catalogue.io import parse_event
from catalogue.model import SeedObject


class CatalogTests(unittest.TestCase):
    def test_publishes_an_approved_draft(self):
        code = "DR-099"
        catalogue = Catalog({code: SeedObject(code, "drawings")})
        rows = [
            {"id": "draft", "op": "submit", "code": code, "revision": 1,
             "metadata": {"title": "Harbour in Fog", "year": 1892, "tags": []}},
            {"id": "approved", "op": "approve", "code": code, "revision": 1},
            {"id": "publish", "op": "publish", "code": code, "revision": 1},
        ]
        catalogue.apply(map(parse_event, rows))
        snapshot = catalogue.snapshot()
        self.assertEqual(snapshot["catalog"], [
            {"code": code, "collection": "drawings", "revision": 1,
             "title": "Harbour in Fog", "year": 1892, "tags": []},
        ])
        self.assertEqual([entry["id"] for entry in snapshot["audit"]], ["draft", "approved", "publish"])
