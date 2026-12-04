from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import test_workbook_review_handoff
from test_xlsx_compact_review import expand

from mygalia.cocoon import CocoonRedactor
from mygalia.harness import fit_wide_review
from mygalia.workspace import Workspace
from mygalia.xlsx import _CellSnapshot, workbook_change_summary, workbook_delta


class WorkbookSummaryTests(unittest.TestCase):
    def test_summary_over_6144_bytes_counts_cells_formulas_cached_changes_and_rows(self):
        before = {"Calc": {(16, 1): _CellSnapshot("number", "1", "1+1", ())}, "Unchanged": {}, "Old tab": {}}
        after = {"Calc": {(16, 1): _CellSnapshot("number", "2", "1+1", ())}, "Unchanged": {}, "New tab": {}}
        after["Calc"].update({(row, 2): _CellSnapshot("text", "a" * 170 + str(row), None, ())
                              for row in range(24, 74)})
        with self.assertRaisesRegex(ValueError, "Complete XLSX"):
            workbook_delta(before, after)
        result = workbook_change_summary(before, after)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["unchanged_sheets"], ["Unchanged"])
        self.assertEqual(result["omitted_sheets"], 0)
        states = {row["sheet"]: row for row in result["changed_sheets"]}
        self.assertEqual(states["Calc"], {"sheet": "Calc", "change": "modified", "changed_cells": 51,
                                         "formula_cells": 1, "first_row": 16, "last_row": 73, "start": 16})
        self.assertEqual(states["New tab"]["start"], 1)
        self.assertEqual(states["Old tab"]["change"], "removed")
        self.assertNotIn("start", states["Old tab"])

    def test_exact_diff_fits_repeated_transitions_without_combining_distinct_caches(self):
        old = _CellSnapshot("number", "10", "SUM(A1:A5)", ())
        repaired = _CellSnapshot("number", "15", "SUM(A1:A5)", ())
        different = _CellSnapshot("number", "16", "SUM(A1:A5)", ())
        label = "requires correction " + "a" * 150
        before = {"Calc": {(1, 1): old, (2, 1): old, (3, 1): old, (4, 1): repaired}, "Unchanged": {}}
        after = {"Calc": {(1, 1): repaired, (2, 1): different, (3, 1): repaired, (4, 1): repaired},
                 "Unchanged": {}}
        after["Calc"].update({(row, 2): _CellSnapshot("text", label, None, ()) for row in range(24, 74)})
        delta = workbook_delta(before, after)
        positions = ",".join(f"B{row}" for row in range(24, 74))
        self.assertIn(f'"Calc"!{positions} (absent) -> "{label}"', delta)
        self.assertIn('"Calc"!A1,A3 formula "=SUM(A1:A5)" [cache 10] -> formula "=SUM(A1:A5)" [cache 15]', delta)
        self.assertIn('"Calc"!A2 formula "=SUM(A1:A5)" [cache 10] -> formula "=SUM(A1:A5)" [cache 16]', delta)
        self.assertNotIn("A4", delta)
        self.assertNotIn("Unchanged", delta)
        self.assertLess(len(delta.encode()), 750)
        path = "book.xlsx"
        with TemporaryDirectory() as location:
            prompt, _ = fit_wide_review(Workspace(Path(location)), {}, {}, [path], {"task": "Review the changes."},
                                        {}, 1200, workbook_diffs={path: delta},
                                        workbook_summaries={path: workbook_change_summary(before, after)})
        packet = json.loads(prompt)
        self.assertEqual(packet["workbook_diff"], {path: delta})
        self.assertEqual(packet["uncovered_files"], 0)
        self.assertNotIn("workbook_summary", packet)

    def test_summary_budget_keeps_whole_names_and_explicit_omission_count(self):
        names = {"repeatable": {}, "onglet-" + "é" * 500: {}}
        with patch("mygalia.xlsx._REVIEW_SUMMARY_BYTES", 250):
            result = workbook_change_summary(names, names)
        self.assertEqual(result["omitted_sheets"], 1)
        self.assertEqual(result["unchanged_sheets"], ["repeatable"])
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()), 250)

    def test_harness_uses_summary_only_with_valid_snapshots_and_preserves_old_preview(self):
        fixture = test_workbook_review_handoff.WorkbookReviewHandoffTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        with (patch("mygalia.xlsx._REVIEW_DIFF_BYTES", 100),
              patch("mygalia.xlsx_compact_review._REVIEW_DIFF_BYTES", 100)):
            _, packet = fixture.run_review()
        self.assertEqual(packet["uncovered_files"], 1)
        self.assertNotIn("workbook_diff", packet)
        summary = packet["workbook_summary"]["book.xlsx"]
        self.assertEqual(summary["status"], "partial")
        self.assertEqual(summary["changed_sheets"][0]["sheet"], "Ledger")
        self.assertEqual(summary["changed_sheets"][0]["start"], 1)
        self.assertEqual(summary["changed_sheets"][0]["changed_cells"], 3)
        with patch("mygalia.xlsx.snapshot_workbook", side_effect=ValueError("Snapshot unavailable")):
            _, packet = fixture.run_review()
        self.assertEqual(packet["uncovered_files"], 1)
        self.assertNotIn("workbook_summary", packet)
        self.assertIn('B1=formula "SUM(A1,4)"; cached 12', packet["tables"])

    def test_harness_sends_exact_compact_diff_when_text_overflows(self):
        fixture = test_workbook_review_handoff.WorkbookReviewHandoffTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        with patch("mygalia.xlsx._REVIEW_DIFF_BYTES", 100):
            system, packet = fixture.run_review()
        self.assertIn("exact compact worksheet cell comparison", system)
        self.assertEqual(packet["uncovered_files"], 0)
        self.assertNotIn("workbook_summary", packet)
        cells = expand(packet["workbook_diff"]["book.xlsx"])["Ledger"]
        self.assertEqual(len(cells), 3)
        old, new = cells[1, 2]
        self.assertEqual((old.formula, old.value), ("A1+1", "3"))
        self.assertEqual((new.formula, new.value), ("SUM(A1,4)", "12"))
        self.assertTrue(cells[1, 3][1].value.startswith("__COCOON_"))

    def test_harness_uses_compact_diff_when_text_does_not_fit_full_request(self):
        fixture = test_workbook_review_handoff.WorkbookReviewHandoffTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        # The renderer can produce the whole text, but it does not fit alongside the review instructions.
        delta = "Complete workbook delta.\n" + "é" * 2200
        with patch("mygalia.xlsx.workbook_delta", return_value=delta):
            system, packet = fixture.run_review(input_bytes=4500)
        self.assertIn("exact compact worksheet cell comparison", system)
        self.assertEqual(packet["uncovered_files"], 0)
        self.assertNotIn("workbook_summary", packet)
        cells = expand(packet["workbook_diff"]["book.xlsx"])["Ledger"]
        self.assertEqual(cells[1, 2][1].value, "12")

    def test_full_diff_takes_precedence_over_masked_and_bounded_summary(self):
        with TemporaryDirectory() as location:
            workspace = Workspace(Path(location))
            path = "book.xlsx"
            label = "owner@example.test"
            before = {label: {(5, 1): _CellSnapshot("text", "a", None, ())}}
            after = {label: {(5, 1): _CellSnapshot("text", "b", None, ())}}
            summary = workbook_change_summary(before, after)
            data = {"task": "Review the workbook.", "patch": "", "small_files": "", "tables": "Fallback preview"}
            redactor = CocoonRedactor()
            mask = lambda packet: deepcopy(redactor).mask(packet)
            exact = workbook_delta(before, after)
            for delta, complete in ((exact, True), (exact + "z" * 1200, False)):
                with self.subTest(complete=complete):
                    prompt, _ = fit_wide_review(workspace, {}, {}, [path], data, {"tables": 1200}, 620, mask=mask,
                                                workbook_diffs={path: delta}, workbook_summaries={path: summary})
                    raw = json.loads(prompt)
                    outgoing = mask(raw)
                    wire = json.dumps(outgoing, ensure_ascii=False, separators=(",", ":"))
                    self.assertLessEqual(len(wire.encode()), 620)
                    self.assertNotIn(label, wire)
                    if complete:
                        self.assertEqual(raw["workbook_diff"], {path: exact})
                        self.assertNotIn("workbook_summary", raw)
                        self.assertEqual(raw["uncovered_files"], 0)
                    else:
                        self.assertNotIn("workbook_diff", raw)
                        self.assertEqual(raw["workbook_summary"], {path: summary})
                        self.assertEqual(raw["uncovered_files"], 1)
                        self.assertIn("__COCOON_", outgoing["workbook_summary"][path]["changed_sheets"][0]["sheet"])

    def test_mask_expansion_reduces_the_preview_before_falling_back_from_a_complete_diff(self):
        with TemporaryDirectory() as location:
            path = "book.xlsx"
            workspace = Workspace(Path(location))
            delta = workbook_delta({}, {"Sheet": {(1, 1): _CellSnapshot("number", "10", None, ())}})
            summary = workbook_change_summary({}, {"Sheet": {}})
            data = {"task": "Check the total.", "patch": "", "small_files": "", "tables": "x" * 260}

            def expand(packet):
                exact = packet.get("workbook_diff")
                if exact:
                    return {**packet, "workbook_diff": {path: exact[path] + "z" * 140}}
                return packet

            prompt, _ = fit_wide_review(workspace, {}, {}, [path], data, {"tables": 1200}, 620, mask=expand,
                                        workbook_diffs={path: delta}, workbook_summaries={path: summary})
            raw = json.loads(prompt)
            self.assertEqual(raw["workbook_diff"], {path: delta})
            self.assertNotIn("workbook_summary", raw)
            self.assertLess(len(raw["tables"]), len(data["tables"]))
            self.assertLessEqual(len(json.dumps(expand(raw), ensure_ascii=False, separators=(",", ":")).encode()), 620)
