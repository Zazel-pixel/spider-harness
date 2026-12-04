import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mygalia.bancs.enterprise_cases import ENTERPRISE_CASES
from mygalia.harness import (Harness, Verification, review_quote_matches, workbook_failure_evidence,
                                    workbook_formula_hint, workbook_program_oracle_targets)
from mygalia.models import Usage
from mygalia.sandbox import CommandResult
from mygalia.workspace import Workspace
from mygalia.workers import WorkerReport
from mygalia.xlsx import fill_cells, read_sheet


BOOK = "out/budget.xlsx"
FORMULA = "B4-100"


class FixtureWorkers:
    def run(self, worker, root, instruction, **options):
        data = {"files": [BOOK]} if worker == "spider" else {}
        return WorkerReport(worker, 0, data, Usage())


class FixtureOracle:
    def run(self, root, *_args, **_kwargs):
        result = read_sheet(Workspace(root), BOOK, sheet="Budget", cell="E5")
        passed = result.endswith(f'E5=formula "{FORMULA}"; cached 29900')
        return CommandResult(int(not passed), f"Budget!E5 formula must be {FORMULA}" if not passed else "")


class FixtureFrontier:
    input_bytes = 8000

    def __init__(self, *, inspect_first=False):
        self.usage = Usage()
        self.calls = []
        self.inspect_first = inspect_first

    def call(self, system, prompt, *, phase, **options):
        self.calls.append((phase, json.loads(prompt)))
        self.usage.calls += 1
        if self.inspect_first and len(self.calls) == 1:
            return '{"action":"inspect","items":[{"kind":"sheet","path":"out/budget.xlsx","sheet":"Budget"}]}'
        if phase in {"xlsx_work", "xlsx_recovery"}:
            edits = [{"sheet": "Budget", "cell": "E5", "formula": FORMULA}]
            return json.dumps({"action": "change", "items": [{
                "kind": "sheet", "path": BOOK, "sheet": "Budget", "cells_json": json.dumps(edits),
            }]})
        return '{"action":"finish"}'


class WorkbookFailureEvidenceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        path = self.root / BOOK
        path.parent.mkdir()
        case = next(case for case in ENTERPRISE_CASES if case.slug == "biz-xlsx-budget")
        path.write_bytes(case.sources()[BOOK])
        self.workspace = Workspace(self.root)

    def test_exact_address_reads_formula_and_keeps_absent_cells_distinct(self):
        view = read_sheet(self.workspace, BOOK, sheet="Budget", cell="$E$5")
        self.assertIn('selected cell E5\nE5=formula "SUM(E2:E4)"', view)
        self.assertNotIn("A4=", view)
        self.assertTrue(read_sheet(self.workspace, BOOK, sheet="Budget", cell="G40").endswith("G40=(absent)"))
        with self.assertRaises(ValueError):
            read_sheet(self.workspace, BOOK, sheet="Budget", cell="E5:E6")

    def test_workbook_review_quote_must_match_the_actual_cell(self):
        value = read_sheet(self.workspace, BOOK, sheet="Budget", cell="E5").splitlines()[-1]
        self.assertTrue(review_quote_matches(self.workspace, {"path": BOOK, "quote": "Budget!" + value}))
        self.assertFalse(review_quote_matches(self.workspace, {"path": BOOK, "quote": "Budget!" + value + "1"}))
        self.assertFalse(review_quote_matches(self.workspace, {"path": BOOK, "quote": "Other!" + value}))

    def test_long_formulas_with_equal_cache_do_not_share_a_review_quote(self):
        prefix = "SUM(" + "0," * 53
        fill_cells(self.workspace, BOOK, "Budget", [{"cell": "E5", "formula": prefix + "A100)"}])
        quote_line = read_sheet(self.workspace, BOOK, sheet="Budget", cell="E5").splitlines()[-1]
        quote = {"path": BOOK, "quote": "Budget!" + quote_line}
        self.assertIn("A100)", quote_line)
        self.assertTrue(review_quote_matches(self.workspace, quote))
        fill_cells(self.workspace, BOOK, "Budget", [{"cell": "E5", "formula": prefix + "B100)"}])
        self.assertFalse(review_quote_matches(self.workspace, quote))

    def test_clipped_cell_preview_is_neither_a_quote_nor_a_formula_repair_witness(self):
        fill_cells(self.workspace, BOOK, "Budget", [{"cell": "E5", "value": "texte détaillé " * 90}])
        excerpt = read_sheet(self.workspace, BOOK, sheet="Budget", cell="E5", byte_limit=180).splitlines()[-1]
        self.assertIn("E5=(partial cell preview; ", excerpt)
        evidence = f"{BOOK} · Budget!{excerpt}"
        with patch("mygalia.harness.workbook_failure_evidence", return_value=evidence):
            self.assertFalse(review_quote_matches(self.workspace, {"path": BOOK, "quote": "Budget!" + excerpt}))
        self.assertFalse(workbook_formula_hint("Budget!E5 formula must be B4-100", evidence))

    def test_inspection_pages_keep_the_cursor_and_move_to_unseen_rows(self):
        fill_cells(self.workspace, BOOK, "Budget", [
            {"cell": f"B{row}", "value": f"Record {row} " + "Prévision " * 9}
            for row in range(20, 38)
        ])
        item = {"kind": "sheet", "path": BOOK, "sheet": "Budget", "start": 20}
        action = {"action": "inspect", "items": [item]}
        first = Harness._tools(self.workspace, action, workbook_tools=True)
        wide = Harness._tools(self.workspace, action, workbook_tools=True, wide_read=True)
        cursor = int(re.search(r"^Next start row: (\d+)$", first, re.MULTILINE)[1])
        self.assertGreater(cursor, 20)
        self.assertIn("B20=", first)
        self.assertNotIn(f"B{cursor}=", first)
        self.assertIn(f"B{cursor}=", wide)
        self.assertLessEqual(len(first.removeprefix(BOOK + ": ").encode()), 580)
        self.assertLessEqual(len(wide.removeprefix(BOOK + ": ").encode()), 1200)
        item["start"] = cursor
        following = Harness._tools(self.workspace, action, workbook_tools=True)
        self.assertIn(f"B{cursor}=", following)
        self.assertNotIn("B20=", following)

    def test_repeated_sheet_inspection_points_to_the_visible_rows_and_cursor(self):
        parents = FixtureFrontier()
        inspect = json.dumps({"action": "inspect", "items": [{"kind": "sheet", "path": BOOK, "sheet": "Budget"}]})

        class RepeatedInspector:
            input_bytes = 8000
            usage = parents.usage
            calls = parents.calls

            def call(self, system, prompt, *, phase, **options):
                if len(self.calls) < 2:
                    self.calls.append((phase, json.loads(prompt)))
                    self.usage.calls += 1
                    return inspect
                return parents.call(system, prompt, phase=phase, **options)

        class GenericFailure(FixtureOracle):
            def run(self, root, *args, **kwargs):
                result = super().run(root, *args, **kwargs)
                return CommandResult(result.code, "The workbook control failed." if result.code else "")

        report = Harness(GenericFailure(), RepeatedInspector(), FixtureWorkers(), max_calls=5,
                         strategy="vorace", profile="enterprise").run(
            self.root, "Correct the formula of the affected budget cell.", Verification(("verify",)),
        )
        self.assertEqual(report.status, "verified")
        _, request = parents.calls[2]
        self.assertIn("worksheet rows already shown", request["feedback"])
        self.assertIn("Next start row as start", request["feedback"])

    def test_program_keeps_only_declared_target_coordinates_from_a_failed_oracle(self):
        output = "Budget!E9 and unrelated!C1 contain private values. 'Plan joint'!$B$2 failed; Budget!E5 expected private."
        targets = {"Budget": ((5, 5, 5, 5),), "Plan joint": ((2, 2, 7, 3),)}
        self.assertEqual(workbook_program_oracle_targets(output, targets),
                         [{"sheet": "Budget", "cell": "E5"}, {"sheet": "Plan joint", "cell": "B2"}])

    def test_program_uses_bare_assertion_coordinates_only_within_the_declared_scope(self):
        bounds = {"Synthèse": ((2, 4, 4, 6),), "Détail": ((2, 4, 11, 8),), "Journal": ((2, 1, 2, 3),)}
        message = "AssertionError: Valeur de clôture incorrecte à D2"
        leading_lines = "Traceback (most recent call last):\n    unsupported at C2\n"
        self.assertEqual(workbook_program_oracle_targets(leading_lines + message, bounds), [
            {"sheet": "Synthèse", "cell": "D2"}, {"sheet": "Détail", "cell": "D2"},
        ])
        self.assertEqual(workbook_program_oracle_targets(leading_lines + "RuntimeError: failed at D2", bounds), [])
        self.assertEqual(workbook_program_oracle_targets(message + " and 'Journal'!B2", bounds),
                         [{"sheet": "Journal", "cell": "B2"}])

    def test_first_work_call_receives_failed_workbook_cell_and_applies_formula(self):
        frontier = FixtureFrontier()
        report = Harness(FixtureOracle(), frontier, FixtureWorkers(), max_calls=3,
                         vorace=True, profile="enterprise").run(
            self.root, "Correct the formula of the affected budget cell.", Verification(("verify",)),
        )
        self.assertEqual(report.status, "verified")
        self.assertEqual([phase for phase, _ in frontier.calls], ["xlsx_work", "xlsx_review"])
        self.assertIn('Budget!E5=formula "SUM(E2:E4)"', frontier.calls[0][1]["observation"])
        self.assertTrue(read_sheet(self.workspace, BOOK, sheet="Budget", cell="E5").endswith("cached 29900"))

    def test_failure_reads_only_the_named_cells_of_a_unique_workbook(self):
        failure = "'Référentiel'!A1 invalid\nBudget!E5 formula mismatch"
        evidence = workbook_failure_evidence(self.workspace, [BOOK], failure)
        self.assertIn("Référentiel!A1=", evidence)
        self.assertIn("Budget!E5=", evidence)
        self.assertEqual(workbook_failure_evidence(self.workspace, [BOOK, "else.xlsx"], failure), "")

    def test_exact_oracle_evidence_ends_a_followup_inspection_loop(self):
        frontier = FixtureFrontier(inspect_first=True)
        report = Harness(FixtureOracle(), frontier, FixtureWorkers(), max_calls=5,
                         vorace=True, profile="enterprise").run(
            self.root, "Correct the formula of the affected budget cell.", Verification(("verify",)),
        )
        self.assertEqual(report.status, "verified")
        self.assertEqual([phase for phase, _ in frontier.calls], ["xlsx_work", "xlsx_recovery", "xlsx_review"])
        self.assertIn('Budget!E5=formula "SUM(E2:E4)"', frontier.calls[1][1]["observation"])

    def test_formula_hint_requires_a_supported_formula_for_the_visible_cell(self):
        from mygalia.harness import workbook_formula_hint

        evidence = workbook_failure_evidence(self.workspace, [BOOK], "Budget!E5 invalid")
        explicit = "Budget!E5 formula must be B4-100, got None"
        self.assertEqual(workbook_formula_hint(f"Traceback (most recent call last):\nAssertionError: {explicit}",
                                               evidence), explicit)
        self.assertFalse(workbook_formula_hint("Budget!E5 formula must be INDIRECT(B4), got None", evidence))
        self.assertFalse(workbook_formula_hint("Budget!E4 formula must be B4-100, got None", evidence))
        self.assertFalse(workbook_formula_hint("Budget!E5 ne correspond pas au mouvement à rapprocher", evidence))

    def test_cell_address_without_expected_formula_allows_complementary_inspections(self):
        (self.root / "rule.md").write_text("Rapprocher le total selon la règle B4-100.\n")
        (self.root / "weights.csv").write_text("id,units\nchecking,100\n")

        class AddressOnlyOracle(FixtureOracle):
            def run(self, root, *_args, **_kwargs):
                result = super().run(root)
                return CommandResult(result.code, "AssertionError: Budget!E5 ne correspond pas au dossier"
                                     if result.code else "")

        class MultipleSourceFrontier(FixtureFrontier):
            def call(self, system, prompt, *, phase, **options):
                packet = json.loads(prompt)
                if len(self.calls) < 2:
                    self.calls.append((phase, packet))
                    self.usage.calls += 1
                    if phase != "xlsx_work":
                        return '{"action":"stop","summary":"Need the source rule before editing"}'
                    if len(self.calls) == 1:
                        return json.dumps({"action": "inspect", "items": [
                            {"kind": "sheet", "path": BOOK, "sheet": "Budget", "match": "E5"},
                            {"kind": "read", "path": "weights.csv"},
                            {"kind": "list"},
                        ]})
                    return '{"action":"inspect","items":[{"kind":"read","path":"rule.md"}]}'
                if phase == "xlsx_work" and "Rapprocher le total" not in packet["observation"]:
                    return '{"action":"stop","summary":"The rule was not provided"}'
                return super().call(system, prompt, phase=phase, **options)

        frontier = MultipleSourceFrontier()
        report = Harness(AddressOnlyOracle(), frontier, FixtureWorkers(), max_calls=6,
                         vorace=True, profile="enterprise").run(
            self.root, "Reconcile the workbook based on the source rules.", Verification(("verify",)),
        )
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.events, ["inspect", "inspect", "change", "finish"])
        self.assertEqual([phase for phase, _ in frontier.calls],
                         ["xlsx_work", "xlsx_work", "xlsx_work", "xlsx_review"])
        self.assertGreater(report.frontier_phases[1]["inspection_visibility"]["new"], 0)
        self.assertIn("Budget!E5", frontier.calls[1][1]["observation"])

    def test_conflicting_cell_and_action_worksheet_leaves_the_workbook_untouched(self):
        original = (self.root / BOOK).read_bytes()
        with self.assertRaisesRegex(ValueError, "disagrees"):
            fill_cells(self.workspace, BOOK, "Budget", [
                {"sheet": "Référentiel", "cell": "E5", "formula": FORMULA},
            ])
        self.assertEqual((self.root / BOOK).read_bytes(), original)
