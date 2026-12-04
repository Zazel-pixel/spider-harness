from copy import deepcopy
import unittest

from mygalia.records_allocation import calculate_allocation, parse_allocation


_SCOPE = {
    "records": "requests.csv", "capacities": "limits.json", "cutoff": "2031-02-01",
    "fields": {"id": "request", "revision": "rev", "known": "published", "group": "region",
               "quantity": "units", "priority": "service", "status": "state",
               "capacity_group": "area", "capacity": "limit"},
    "eligible_status": "ready", "priorities": ["urgent", "standard"],
    "columns": {"reference": "id", "territory": "group", "requested": "quantity", "provided": "granted",
                "unfilled": "shortfall", "rank": "priority", "version": "revision", "state": "status"},
    "summary": {"cutoff": "as_of", "total_granted": "total", "conflicts": "review", "groups": "by_region"},
}


def request(identifier, *, rev=1, published="2031-02-01", business_group="02", units=2, service="urgent", state="ready"):
    return {"request": identifier, "rev": rev, "published": published, "region": business_group,
            "units": units, "service": service, "state": state}


class RecordsAllocationTests(unittest.TestCase):
    def setUp(self):
        self.scope = deepcopy(_SCOPE)
        self.inputs = {"requests.csv": [request("007")], "limits.json": [{"area": "02", "limit": 4}]}

    def test_selects_current_revisions_reports_conflicts_and_allocates_in_declared_order(self):
        duplicate = request("002", rev="10", units="03")
        self.inputs = {
            "requests.csv": [
                request("009", service="standard"), request("010", units=4),
                request("002", rev="2", units=9), request("017", business_group="10", units=1),
                duplicate, dict(reversed(list(duplicate.items()))),
                request("002", rev="unexpected", published="2031-02-02", units=33),
                request("021", rev=2), request("021", rev=2, business_group="10", state="cancelled"),
                request("015", rev=2, units=True), request("015", rev=2, units=1),
                request("001"), request("001", rev=2, business_group="missing", service="unsupported", state="cancelled"),
            ],
            "limits.json": [{"area": "unused", "limit": 7}, {"area": "10", "limit": "0"}, {"area": "02", "limit": "05"}],
        }
        before = deepcopy(self.inputs)
        normalized = parse_allocation(self.scope, self.inputs)
        result = calculate_allocation(normalized, self.inputs)
        self.assertEqual(self.inputs, before)
        self.assertEqual(normalized, self.scope)
        self.assertIsNot(normalized["fields"], self.scope["fields"])
        self.assertEqual(result["rows"], [
            {"reference": "002", "territory": "02", "requested": 3, "provided": 3,
             "unfilled": 0, "rank": "urgent", "version": 10, "state": "ready"},
            {"reference": "010", "territory": "02", "requested": 4, "provided": 2,
             "unfilled": 2, "rank": "urgent", "version": 1, "state": "ready"},
            {"reference": "017", "territory": "10", "requested": 1, "provided": 0,
             "unfilled": 1, "rank": "urgent", "version": 1, "state": "ready"},
            {"reference": "009", "territory": "02", "requested": 2, "provided": 0,
             "unfilled": 2, "rank": "standard", "version": 1, "state": "ready"},
        ])
        self.assertEqual(result["summary"], {
            "as_of": "2031-02-01", "total": 5, "review": ["015", "021"],
            "by_region": {"02": {"granted": 5, "shortfall": 4}, "10": {"granted": 0, "shortfall": 1},
                          "unused": {"granted": 0, "shortfall": 0}},
        })

    def test_validates_exact_mapping_and_actual_table_columns(self):
        cases = (
            ({"extra": "field"}, "requires records"),
            ({"records": "missing.csv"}, "distinct declared"),
            ({"capacities": "requests.csv"}, "distinct declared"),
            ({"fields": self.scope["fields"] | {"revision": "missing"}}, "column missing"),
            ({"fields": self.scope["fields"] | {"capacity_group": "region"}}, "column missing"),
            ({"fields": self.scope["fields"] | {"extra": "rev"}}, "required role"),
            ({"cutoff": "2031-02-31"}, "cutoff keys"),
            ({"eligible_status": ""}, "eligible status"),
            ({"priorities": ["urgent", "urgent"]}, "unique ordered"),
            ({"columns": {"header": "missing"}}, "supported values"),
            ({"columns": {"bad\nheader": "id"}}, "supported values"),
            ({"summary": self.scope["summary"] | {"groups": "total"}}, "distinct output name"),
            ({"summary": {"cutoff": "as_of"}}, "distinct output name"),
        )
        for changes, reason in cases:
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, reason):
                parse_allocation(self.scope | changes, self.inputs)
        self.inputs["requests.csv"].append({"request": "008"})
        with self.assertRaisesRegex(ValueError, "column missing"):
            parse_allocation(self.scope, self.inputs)

    def test_can_validate_declared_paths_before_loading_tables(self):
        paths = list(self.inputs)
        self.assertEqual(parse_allocation(self.scope, paths), self.scope)
        self.assertEqual(parse_allocation(self.scope, tuple(paths)), self.scope)
        with self.assertRaisesRegex(ValueError, "distinct declared input paths"):
            parse_allocation(self.scope, ["requests.csv"])
        with self.assertRaisesRegex(ValueError, "loaded input tables"):
            calculate_allocation(self.scope, paths)
        revised = self.scope | {"fields": self.scope["fields"] | {"revision": "missing"}}
        self.assertEqual(parse_allocation(revised, paths), revised)
        with self.assertRaisesRegex(ValueError, "column missing"):
            calculate_allocation(revised, self.inputs)

    def test_rejects_bad_capacities_eligible_priorities_and_unknown_groups(self):
        original_limits = self.inputs["limits.json"]
        self.inputs["limits.json"] = original_limits + [original_limits[0].copy()]
        with self.assertRaisesRegex(ValueError, "capacity groups must be unique"):
            calculate_allocation(self.scope, self.inputs)
        self.inputs["limits.json"] = original_limits
        for record, reason in ((request("007", business_group="other"), "no declared group capacity"),
                               (request("007", service="other"), "unsupported priority"),
                               (request(7), "must be nonempty text"),
                               (request("007", business_group=2), "must be nonempty text"),
                               (request("007", units=False), "nonnegative integers"),
                               (request("007", rev="-2"), "nonnegative integers")):
            with self.subTest(record=record), self.assertRaisesRegex(ValueError, reason):
                calculate_allocation(self.scope, self.inputs | {"requests.csv": [record]})
        with self.assertRaisesRegex(ValueError, "nonnegative integers"):
            calculate_allocation(self.scope, self.inputs | {"limits.json": [{"area": "02", "limit": "3.5"}]})

    def test_empty_request_table_still_reports_every_configured_group(self):
        empty = self.inputs | {"requests.csv": []}
        self.assertEqual(calculate_allocation(self.scope, empty), {"rows": [], "summary": {
            "as_of": "2031-02-01", "total": 0, "review": [], "by_region": {"02": {"granted": 0, "shortfall": 0}},
        }})
