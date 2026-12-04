from copy import deepcopy
import unittest

from mygalia.records_payout import calculate_payout, parse_payout


_CUTOFF = "2031-02-15"
_SCOPE = {
    "items": "register.csv", "terms": "contracts.json", "changes": "movements.csv", "cutoff": _CUTOFF,
    "item_fields": {"id": "reference", "category": "class", "currency": "unit", "effective": "event_date"},
    "term_fields": {"category": "class", "currency": "unit", "effective": "valid_from", "known": "available",
                    "revision": "version", "deductible": "retention", "share": "share", "cap": "limit"},
    "change_fields": {"id": "item", "key": "event", "known": "available", "revision": "version",
                      "state": "state", "value": "entry"},
    "included_state": "confirmed", "share_denominator": 10_000,
    "statuses": {"calculated": "READY", "review": "CHECK"},
    "reasons": {"calculated": "COMPUTED", "missing_term": "MISSING", "term_conflict": "UNCLEAR_TERMS",
                "change_conflict": "UNCLEAR_CHANGES"},
    "columns": {"identifier": "id", "unit": "currency", "outcome": "status", "note": "reason",
                "revision": "revision", "entered": "amount", "retained": "deductible", "share": "share",
                "ceiling": "cap", "proposal": "result"},
    "summary": {"cutoff": "calendar", "calculated": "completed", "review": "waiting",
                "review_ids": "unsettled", "groups": "by_unit"},
    "group_fields": {"calculated": "completed", "review": "waiting", "amount": "total_entered",
                     "result": "total_proposed"},
}


def item(identifier, **changes):
    return {"reference": identifier, "class": "base", "unit": "EUR", "event_date": "2031-01-10", **changes}


def term(**changes):
    return {"class": "base", "unit": "EUR", "valid_from": "2031-01-01", "available": _CUTOFF,
            "version": "10", "retention": "1", "share": "5000", "limit": "100", **changes}


def change(identifier, **changes):
    return {"item": identifier, "event": "adjustment", "available": _CUTOFF, "version": "10",
            "state": "confirmed", "entry": "+102", **changes}


class RecordsPayoutTests(unittest.TestCase):
    def setUp(self):
        self.scope = deepcopy(_SCOPE)
        self.inputs = {"register.csv": [item("001")], "contracts.json": [term()],
                       "movements.csv": [change("001")]}

    def test_selects_two_date_axes_numeric_ranks_and_conflicts_before_states(self):
        chosen = term()
        adjustment = change("001")
        self.inputs = {
            "register.csv": [item("006"), item("002", event_date="2031-01-20"), item("003"),
                             item("001"), item("005", unit="USD"), item("004", **{"class": "special"})],
            "contracts.json": [term(version="2", retention=31), chosen, dict(reversed(list(chosen.items()))),
                               term(valid_from="2031-01-20", version="1", retention=0, share=10_000, limit=50),
                               term(version="bad", available="2031-02-16"),
                               term(version="bad", valid_from="2031-07-01"),
                               term(**{"class": "special", "memo": True}),
                               term(**{"class": "special", "memo": 1})],
            "movements.csv": [change("001", version="2", entry=1999), adjustment,
                              dict(reversed(list(adjustment.items()))),
                              change("001", available="2031-02-16", version="bad", entry=1999),
                              change("002", entry=100), change("002", event="rebate", entry="-3"),
                              change("003", version="2", entry=99), change("003", state="void", entry="unused"),
                              change("003", event="rebate", entry="-8"),
                              change("004"), change("004", state="pending"),
                              change("005"), change("005", state="pending"),
                              change("006", version="2", entry=20), change("006"),
                              change("006", state="pending")],
        }
        original = deepcopy(self.inputs)
        result = calculate_payout(self.scope, self.inputs)
        self.assertEqual(self.inputs, original)
        self.assertEqual([row["identifier"] for row in result["rows"]], ["001", "002", "003", "004", "005", "006"])
        self.assertEqual(result["rows"][0], {
            "identifier": "001", "unit": "EUR", "outcome": "READY", "note": "COMPUTED", "revision": 10,
            "entered": 102, "retained": 1, "share": 5000, "ceiling": 100, "proposal": 51,
        })
        self.assertEqual([row["proposal"] for row in result["rows"]], [51, 50, 0, None, None, None])
        self.assertEqual(result["rows"][2]["entered"], 0)
        self.assertEqual([row["note"] for row in result["rows"]][3:], ["UNCLEAR_TERMS", "MISSING", "UNCLEAR_CHANGES"])
        for row in result["rows"][3:]:
            self.assertEqual(row["outcome"], "CHECK")
            self.assertTrue(all(row[key] is None for key in ("revision", "entered", "retained", "share", "ceiling", "proposal")))
        self.assertEqual(result["summary"], {
            "calendar": _CUTOFF, "completed": 3, "waiting": 3, "unsettled": ["004", "005", "006"],
            "by_unit": {"EUR": {"completed": 3, "waiting": 2, "total_entered": 199, "total_proposed": 101},
                        "USD": {"completed": 0, "waiting": 1, "total_entered": 0, "total_proposed": 0}},
        })

    def test_aggregate_uses_exact_rounded_item_results(self):
        self.inputs["register.csv"] = [item("010"), item("007"), item("022")]
        self.inputs["contracts.json"] = [term(retention=2, share=1, limit="100000000000000000000")]
        self.inputs["movements.csv"] = [change("010", entry=3), change("007", entry=3), change("022", entry=1)]
        result = calculate_payout(self.scope | {"share_denominator": 2}, self.inputs)
        self.assertEqual([row["proposal"] for row in result["rows"]], [1, 1, 0])
        self.assertEqual(result["summary"]["by_unit"]["EUR"]["total_proposed"], 2)

        self.inputs["register.csv"] = [item("001")]
        self.inputs["movements.csv"] = [change("001", entry="18014398509481987")]
        result = calculate_payout(self.scope | {"share_denominator": 2}, self.inputs)
        self.assertEqual(result["rows"][0]["proposal"], 9007199254740993)

    def test_uses_typed_cutoffs_across_timezone_offsets(self):
        cutoff = "2031-02-15T12:00:00Z"
        self.inputs["contracts.json"] = [term(available="2031-02-15T14:00:00+02:00"),
                                         term(available="2031-02-15T11:01:00-01:00", version=11)]
        self.inputs["movements.csv"] = [change("001", available="2031-02-15T12:00:00Z"),
                                       change("001", available="2031-02-15T10:01:00-02:00", version=11)]
        result = calculate_payout(self.scope | {"cutoff": cutoff}, self.inputs)
        self.assertEqual(result["rows"][0]["revision"], 10)
        self.assertEqual(result["rows"][0]["proposal"], 51)
        self.assertEqual(result["summary"]["calendar"], cutoff)

    def test_validates_declared_paths_before_loading_actual_table_columns(self):
        paths = list(self.inputs)
        for declared in (paths, tuple(paths), self.inputs):
            parsed = parse_payout(self.scope, declared)
            self.assertEqual(parsed, self.scope)
            self.assertIsNot(parsed["term_fields"], self.scope["term_fields"])
        invalid_field = self.scope["term_fields"] | {"share": "missing"}
        altered = self.scope | {"term_fields": invalid_field}
        self.assertEqual(parse_payout(altered, paths), altered)
        with self.assertRaisesRegex(ValueError, "column missing"):
            parse_payout(altered, self.inputs)
        with self.assertRaisesRegex(ValueError, "loaded input tables"):
            calculate_payout(self.scope, paths)
        with self.assertRaisesRegex(ValueError, "bounded tables"):
            parse_payout(self.scope, self.inputs | {"movements.csv": [change("001")] * 4097})

    def test_rejects_malformed_scope_without_returning_user_values(self):
        invalid = (
            {"colums": {}}, {"items": "outside.csv"}, {"changes": "register.csv"}, {"cutoff": True},
            {"item_fields": {"id": "reference"}}, {"included_state": "\u2028"},
            {"share_denominator": 0}, {"share_denominator": True}, {"share_denominator": "10000"},
            {"columns": {"bad\nname": "id"}}, {"columns": {"header": "UNEXPECTED_PRIVATE"}},
            {"statuses": {"calculated": "SAME", "review": "SAME"}},
            {"reasons": {"calculated": "only"}},
            {"summary": self.scope["summary"] | {"groups": "calendar"}},
            {"group_fields": self.scope["group_fields"] | {"result": "total_entered"}},
        )
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(ValueError) as rejected:
                parse_payout(self.scope | changes, self.inputs)
            self.assertNotIn("UNEXPECTED_PRIVATE", str(rejected.exception))

    def test_rejects_malformed_rows_and_incomparable_times(self):
        invalid = (
            ({"register.csv": [item("001"), item("001")]}, "identifiers must be unique"),
            ({"register.csv": [item(1)]}, "must be nonempty text"),
            ({"register.csv": [item("001", event_date=1)]}, "effective times must use the same type"),
            ({"contracts.json": [term(available=1)]}, "known times and cutoff must use the same type"),
            ({"contracts.json": [term(), term(valid_from=1)]}, "effective times must use the same type"),
            ({"contracts.json": [term(share=True)]}, "nonnegative integers"),
            ({"contracts.json": [term(retention=-1)]}, "nonnegative integers"),
            ({"contracts.json": [term(limit="1.5")]}, "nonnegative integers"),
            ({"movements.csv": [change("001", entry=True)]}, "signed integers"),
            ({"movements.csv": [change("001", entry="1.2")]}, "signed integers"),
            ({"movements.csv": [change("001", event=[])]}, "text identities"),
            ({"movements.csv": [change("001", state="\x05")]}, "must be nonempty text"),
        )
        for tables, message in invalid:
            with self.subTest(tables=tables), self.assertRaisesRegex(ValueError, message):
                calculate_payout(self.scope, self.inputs | tables)

    def test_empty_registry_has_no_output_rows_or_currency_groups(self):
        result = calculate_payout(self.scope, self.inputs | {"register.csv": []})
        self.assertEqual(result, {"rows": [], "summary": {
            "calendar": _CUTOFF, "completed": 0, "waiting": 0, "unsettled": [], "by_unit": {},
        }})


if __name__ == "__main__":
    unittest.main()
