from copy import deepcopy
import unittest

from mygalia.budget_reconciliation import budget_reconciliation
from mygalia.formulas import compile_formula, evaluate_formula


_MOVEMENTS = ("reference", "revision", "captured", "month", "service", "account", "status", "amount")
_LEDGER = "ledger.xlsx::Intake List"
_EXTERNAL = "data/revisions.csv"
_BUDGET = "ledger.xlsx::Team's plan"


def movement(reference, revision, amount, *, captured="2031-02-08", month="2031-02",
             service="North", account="01", status="posted"):
    return dict(zip(_MOVEMENTS, (reference, revision, captured, month, service, account, status, amount), strict=True))


def spec():
    return {
        "sources": [{"table": _LEDGER, "columns": dict(zip(_MOVEMENTS, "ABCDEFGH", strict=True))},
                    {"table": _EXTERNAL, "columns": {name: name for name in _MOVEMENTS}}],
        "parameters": {"table": "settings", "columns": {"month": "period", "cutoff": "through",
                                                         "charge_status": "debit", "credit_status": "credit"}},
        "envelopes": {"table": _BUDGET, "columns": {"service": "A", "account": "B", "cap": "D"}},
        "detail": {"sheet": "Detail sheet", "start": "F5"},
        "summary": {"sheet": "Summary", "start": "D6", "diagnostics": "H20"},
        "labels": {"over": 'Above "plan"', "ok": "On track"},
    }


def inputs():
    movements = [
        movement("001", 1, 45), movement("001", 2, 130, captured="2031-03-05"),
        movement("1", 1, -20, status="credit"), movement("different-account", 1, 40, account="1"),
        movement("withdrawn", 1, 250), movement("changed-period", 1, 900),
        movement("changed-team", 1, 99), movement("same-rank", 0, 10),
        movement("same-rank", 1, 20, month="2031-01"),
        movement("later", 1, 123, captured="2031-03-06", status="pending"),
    ]
    columns = dict(zip(_MOVEMENTS, "ABCDEFGH", strict=True))
    journal = [{"_row": i, **{columns[name]: value for name, value in row.items()}}
               for i, row in enumerate(movements, 2)]
    revisions = [
        movement("001", "02", "+130", captured="2031-03-05"),
        movement("withdrawn", "2", "250", status="withdrawn"),
        movement("changed-period", "2", "901", month="2031-01"),
        movement("same-rank", "1", "30", month="2031-01"),
        movement("changed-team", "2", "100", service="South"),
        movement("missing", "1", "11", service="East"),
        movement("pending", "1", "11", service="East", status="pending"),
        movement("later", "1", "123", captured="2031-03-06", status="pending"),
    ]
    return {
        _LEDGER: journal, _EXTERNAL: revisions,
        "settings": [{"period": "2031-02", "through": "2031-03-05", "debit": "posted", "credit": "credit"}],
        _BUDGET: [{"A": "North", "B": "01", "D": 100, "_row": 9},
                  {"A": "South", "B": "01", "D": 300, "_row": 12},
                  {"A": "North", "B": "1", "D": 200, "_row": 17}],
    }


class BudgetReconciliationTests(unittest.TestCase):
    def test_exact_cents_revisions_ties_and_reconciliation(self):
        schema, source = spec(), inputs()
        saved = deepcopy(source)
        result = budget_reconciliation(source, schema)
        detail, summary, counts = result["groups"]
        self.assertEqual(source, saved)
        self.assertEqual([(group["sheet"], group["start"]) for group in result["groups"]],
                         [("Detail sheet", "F5"), ("Summary", "D6"), ("Summary", "H20")])
        self.assertEqual([row[:2] for row in detail["rows"]], [[130, -20], [100, 0], [40, 0]])
        self.assertEqual(counts["rows"], [[1], [1], [1]])

        first = detail["rows"][0]
        self.assertEqual(first[2:], [{"formula": "F5+G5"}, {"formula": "'Team''s plan'!D9-H5"},
                                     {"formula": 'IF(I5<0,"Above ""plan""","On track")'}])
        self.assertEqual(detail["rows"][2][3], {"formula": "'Team''s plan'!D17-H7"})
        self.assertEqual(summary["rows"], [
            [{"formula": "SUM('Detail sheet'!H5,'Detail sheet'!H7)"},
             {"formula": "SUM('Detail sheet'!I5,'Detail sheet'!I7)"}],
            [{"formula": "SUM('Detail sheet'!H6)"}, {"formula": "SUM('Detail sheet'!I6)"}],
            [{"formula": "SUM(D6:D7)"}, {"formula": "SUM(E6:E7)"}],
        ])
        values = {("Team's plan", "D9"): 100, ("Detail sheet", "H5"): 110, ("Detail sheet", "I5"): 0}
        cache = lambda item: evaluate_formula(compile_formula(item["formula"]), "Detail sheet",
                                              lambda sheet, address: values[sheet, address])
        self.assertEqual(cache(first[3]), -10)
        self.assertEqual(cache(first[4]), "On track")
        values["Detail sheet", "I5"] = -1
        self.assertEqual(cache(first[4]), 'Above "plan"')

        schema["sources"].reverse()
        for path in (_LEDGER, _EXTERNAL):
            source[path].reverse()
        self.assertEqual(budget_reconciliation(source, schema), result)

    def test_contiguous_ranges_and_simple_sheet_names(self):
        source, schema = inputs(), spec()
        schema["detail"]["sheet"] = "Detail"
        schema["envelopes"]["table"] = "ledger.xlsx::Envelope"
        source["ledger.xlsx::Envelope"] = source.pop(_BUDGET)
        rows = source["ledger.xlsx::Envelope"]
        rows[1], rows[2] = rows[2], rows[1]
        groups = budget_reconciliation(source, schema)["groups"]
        self.assertEqual(groups[0]["rows"][0][3]["formula"], "Envelope!D9-H5")
        self.assertEqual(groups[1]["rows"][0][0]["formula"], "SUM(Detail!H5:H6)")
        self.assertEqual(groups[0]["rows"][1][3]["formula"], "Envelope!D17-H6")

    def test_rejects_bad_types_dates_and_envelope_identity_without_leaking_values(self):
        for field, value in (("captured", "2031-02-30"), ("captured", "20310305"), ("month", "2031-99"),
                             ("revision", True), ("amount", "11.50"), ("amount", 1.0), ("reference", 100),
                             ("amount", "invalid-private-text"), ("amount", 10**15)):
            with self.subTest(field=field, kind=type(value).__name__):
                source = inputs()
                source[_EXTERNAL][0][field] = value
                with self.assertRaises(ValueError) as raised:
                    budget_reconciliation(source, spec())
                self.assertNotIn("invalid-private-text", str(raised.exception))

        source = inputs()
        source[_BUDGET][1]["_row"] = source[_BUDGET][0]["_row"]
        with self.assertRaisesRegex(ValueError, "unique physical rows"):
            budget_reconciliation(source, spec())
        source = inputs()
        source[_BUDGET][1]["A"] = source[_BUDGET][0]["A"]
        with self.assertRaisesRegex(ValueError, "service-account pairs"):
            budget_reconciliation(source, spec())

    def test_rejects_ambiguous_settings_and_cell_limit(self):
        source = inputs()
        source["settings"] *= 2
        with self.assertRaisesRegex(ValueError, "exactly one parameter row"):
            budget_reconciliation(source, spec())
        source = inputs()
        source["settings"][0]["credit"] = "posted"
        with self.assertRaisesRegex(ValueError, "states must differ"):
            budget_reconciliation(source, spec())
        source = inputs()
        source[_BUDGET] = [{"A": "North", "B": str(row), "D": 100, "_row": row} for row in range(1, 24)]
        with self.assertRaisesRegex(ValueError, "workbook cell limit"):
            budget_reconciliation(source, spec())


if __name__ == "__main__":
    unittest.main()
