import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mygalia.bancs.enterprise_cases import ENTERPRISE_CASES
from mygalia.workspace import Workspace
from mygalia.xlsx import _CellSnapshot, _coordinates, fill_cells, snapshot_workbook, workbook_delta
from mygalia.xlsx_compact_review import compact_workbook_delta


def expand(delta):
    """Independent decoder used to check the review encoding's round trip."""
    def literal(payload):
        if isinstance(payload, list):
            return payload[0], payload[1] if len(payload) > 1 else ""
        if isinstance(payload, bool):
            return "boolean", "true" if payload else "false"
        if isinstance(payload, int):
            return "number", str(payload)
        return "text", payload

    def snapshot(payload, row):
        if payload is None:
            return None
        if not isinstance(payload, list) or payload[0] != "f":
            return _CellSnapshot(*literal(payload), None, ())
        formula = payload[1]
        if isinstance(formula, int):
            formula = delta["formula_templates"][formula].replace("{row}", str(row))
        attrs = tuple(sorted(payload[3].items())) if len(payload) > 3 else ()
        return _CellSnapshot(*literal(payload[2]), formula, attrs)

    out = {}
    for sheet, workbook in delta["sheets"].items():
        cells = {}
        for row, pattern, after in workbook["rows"]:
            columns, before = workbook["before"][pattern]
            for column, left, right in zip(columns.split(","), before, after, strict=True):
                position = _coordinates(f"{column}{row}")
                assert position not in cells
                cells[position] = snapshot(left, row), snapshot(right, row)
        out[sheet] = cells
    return out


def cell(kind, text="", formula=None, attributes=()):
    return _CellSnapshot(kind, text, formula, attributes)


def wire(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class WorkbookCompactReviewTests(unittest.TestCase):
    def test_round_trip_distinguishes_sparse_blank_absent_and_typed_caches(self):
        before = {"Résultat": {(3, 1): cell("text", ""), (3, 12): cell("blank"),
                               (4, 702): cell("uncached", formula="A1+1", attributes=(("t", "shared"),)),
                               (7, 2): cell("number", "10.00"), (7, 3): cell("text", "010")},
                  "Identique": {(1, 1): cell("text", "même donnée")}}
        after = {"Résultat": {(3, 1): cell("blank"), (3, 5): cell("boolean", "false"),
                              (4, 702): cell("number", "-0", formula="A1+1", attributes=(("t", "shared"),)),
                              (7, 2): cell("number", "1E1"), (7, 3): cell("text", "漢字"),
                              (9, 1): cell("d", "2026-03-31T18:00:00Z"), (9, 2): cell("e", "#N/A")},
                 "Identique": before["Identique"]}
        expected = {position: (before["Résultat"].get(position), after["Résultat"].get(position))
                    for position in before["Résultat"].keys() | after["Résultat"].keys()}
        packed = wire(compact_workbook_delta(before, after))
        self.assertEqual(expand(json.loads(packed)), {"Résultat": expected})
        self.assertNotIn("même donnée", packed)
        self.assertIn('"A,E,L"', packed)

    def test_formula_templates_never_expand_literals_or_existing_markers(self):
        before, after = {}, {}
        for row in (2, 3, 12):
            formula = f'IF(\'Onglet A2\'!$A{row}="A2""A3",B{row}+$A$2,99)'
            before[row, 2] = cell("number", "0", formula)
            after[row, 2] = cell("number", str(row), formula)
            after[row, 3] = cell("text", "{row}", f'IF(A{row}="A2","{{row}}","OK")')
        packed = compact_workbook_delta({"Synthèse": before}, {"Synthèse": after})
        self.assertIn('IF(\'Onglet A2\'!$A{row}="A2""A3",B{row}+$A$2,99)', packed["formula_templates"])
        self.assertTrue(all('"{row}"' not in template for template in packed["formula_templates"]))
        expected = {position: (before.get(position), after[position]) for position in after}
        self.assertEqual(expand(json.loads(wire(packed))), {"Synthèse": expected})

    def test_preserves_added_and_removed_sheet_presence_without_cells(self):
        packed = compact_workbook_delta({"Old": {}, "Same": {}}, {"New": {}, "Same": {}})
        self.assertEqual(packed["sheets"], {
            "New": {"before": [], "rows": [], "change": "added"},
            "Old": {"before": [], "rows": [], "change": "removed"},
        })

    def test_stable_and_rejects_over_budget_instead_of_truncating(self):
        cells = {(2, 2): cell("number", "1"), (2, 1): cell("number", "2")}
        self.assertEqual(wire(compact_workbook_delta({}, {"Test": cells})),
                         wire(compact_workbook_delta({}, {"Test": dict(reversed(cells.items()))})))
        with self.assertRaisesRegex(ValueError, "cell count"):
            compact_workbook_delta({}, {"Test": {(row, 1): cell("blank") for row in range(1, 4098)}})
        with self.assertRaisesRegex(ValueError, "data size"):
            compact_workbook_delta({}, {"Test": {(1, 1): cell("text", "a" * 524_289)}})
        with self.assertRaisesRegex(ValueError, "output budget"):
            compact_workbook_delta({}, {"Test": {(1, 1): cell("text", "é" * 3200)}})

    def test_real_workbook_formula_edit_round_trips_without_unchanged_sources(self):
        case = next(case for case in ENTERPRISE_CASES if case.slug == "biz-xlsx-budget")
        name = "out/budget.xlsx"
        with TemporaryDirectory() as temporary:
            workspace = Workspace(Path(temporary))
            path = workspace.path(name)
            path.parent.mkdir()
            path.write_bytes(case.sources()[name])
            before = snapshot_workbook(workspace, name)
            fill_cells(workspace, name, "Budget", [{"cell": "E5", "formula": "B4-100"}])
            after = snapshot_workbook(workspace, name)
        compact = compact_workbook_delta(before, after)
        self.assertEqual(expand(compact), {"Budget": {(5, 5): (before["Budget"][5, 5], after["Budget"][5, 5])}})
        self.assertLess(len(wire(compact).encode()), len(wire(workbook_delta(before, after)).encode()))
