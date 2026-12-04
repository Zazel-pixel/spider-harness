import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from mygalia.harness import Harness, Verification, fit_wide_review
from mygalia.models import Usage
from mygalia.sandbox import CommandResult
from mygalia.workers import WorkerReport
from mygalia.workspace import Workspace
from mygalia.xlsx import apply_cells, read_sheet


_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_DOCUMENT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"


class WorkbookReviewHandoffTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.workspace = Workspace(self.root)

    def write_fixture(self):
        with ZipFile(self.root / "book.xlsx", "w", ZIP_DEFLATED) as archive:
            archive.writestr("xl/workbook.xml", f'<workbook xmlns="{_MAIN}" xmlns:r="{_DOCUMENT}">'
                             '<sheets><sheet name="Ledger" sheetId="1" r:id="ledger"/></sheets></workbook>')
            archive.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="{_PACKAGE}">'
                             f'<Relationship Id="ledger" Type="{_DOCUMENT}/worksheet" Target="worksheets/a.xml"/>'
                             '</Relationships>')
            archive.writestr("xl/worksheets/a.xml", f'<worksheet xmlns="{_MAIN}"><sheetData><row r="1">'
                             '<c r="A1"><v>2</v></c><c r="B1"><f>A1+1</f><v>3</v></c></row>'
                             '</sheetData></worksheet>')

    def run_review(self, input_bytes=8000):
        self.write_fixture()
        task = "Update `book.xlsx` with the revised amount and formula, then audit the stored total."

        class Worker:
            def run(self, worker, root, *_args, **_kwargs):
                if worker == "tarantula":
                    apply_cells(Workspace(root), "book.xlsx", [
                        {"sheet": "Ledger", "cell": "A1", "value": 8},
                        {"sheet": "Ledger", "cell": "B1", "formula": "SUM(A1,4)"},
                        {"sheet": "Ledger", "cell": "C1", "value": "receiver@example.test"},
                    ])
                return WorkerReport(worker, 0, {"files": ["book.xlsx"]}, Usage())

        class Check:
            def run(self, root, *_args, **_kwargs):
                preview = read_sheet(Workspace(root), "book.xlsx", sheet="Ledger")
                passed = 'B1=formula "SUM(A1,4)"; cached 12' in preview
                return CommandResult(int(not passed), "independent check")

        class Frontier:
            def __init__(self):
                self.input_bytes = input_bytes
                self.usage = Usage()
                self.requests = []

            def call(self, system, prompt, *, phase, **_kwargs):
                self.requests.append((phase, system, prompt))
                self.usage.calls += 1
                return '{"action":"stop","summary":"The reviewer requests operator confirmation."}'

        frontier = Frontier()
        result = Harness(Check(), frontier, Worker(), max_calls=3, vorace=True, profile="enterprise",
                         cocoon="partial").run(self.root, task, Verification(("verify",)))
        self.assertEqual(result.status, "stopped")
        self.assertEqual(result.verification["code"], 0)
        self.assertEqual(result.changes, ["book.xlsx"])
        self.assertEqual(len(frontier.requests), 1)
        phase, system, prompt = frontier.requests[0]
        self.assertEqual(phase, "xlsx_review")
        self.assertLessEqual(len(system.encode()) + len(prompt.encode()), frontier.input_bytes)
        packet = json.loads(prompt)
        self.assertEqual(packet["task"], task)
        self.assertNotIn("receiver@example.test", prompt)
        return system, packet

    def test_digest_matches_pre_worker_formula_and_cache_in_first_real_workbook_review(self):
        system, packet = self.run_review()
        self.assertEqual(packet["uncovered_files"], 0)
        self.assertEqual(list(packet["workbook_diff"]), ["book.xlsx"])
        delta = packet["workbook_diff"]["book.xlsx"]
        self.assertIn('"Ledger"!A1 2 -> 8', delta)
        self.assertIn('"Ledger"!B1 formula "=A1+1" [cache 3] -> formula "=SUM(A1,4)" [cache 12]', delta)
        self.assertIn('"Ledger"!C1 (absent) -> "__COCOON_', delta)
        self.assertIn("Judge that evidence against the task and choose your review verdict", system)

    def test_workbook_preview_stays_available_when_complete_delta_is_unavailable(self):
        with patch("mygalia.xlsx.workbook_delta", side_effect=ValueError("Complete diff unavailable")):
            _, packet = self.run_review()
        self.assertNotIn("workbook_diff", packet)
        self.assertEqual(packet["uncovered_files"], 1)
        self.assertIn('B1=formula "SUM(A1,4)"; cached 12', packet["tables"])

    def test_workbook_diff_is_atomic_and_coverage_counts_only_the_wire_payload(self):
        delta = "Complete XLSX delta\n" + "a" * 220 + "\n[last line]"
        other = "Complete XLSX delta\n" + "b" * 1700 + "\n[last line]"
        data = {"task": "Compare the two workbooks.", "patch": "", "small_files": "", "tables": "Fallback preview"}

        def grow_after_masking(packet):
            book_diffs = packet.get("workbook_diff")
            if book_diffs and "one.xlsx" in book_diffs:
                return {**packet, "workbook_diff": {**book_diffs, "one.xlsx": book_diffs["one.xlsx"] + "z" * 900}}
            return packet

        for mask, expected in ((None, 1), (grow_after_masking, 2)):
            with self.subTest(masked=mask is not None):
                prompt, _ = fit_wide_review(self.workspace, {}, {}, ["one.xlsx", "two.xlsx"], data,
                                            {"tables": 1200}, 850, mask=mask,
                                            workbook_diffs={"one.xlsx": delta, "two.xlsx": other})
                packet = json.loads(prompt)
                self.assertEqual(packet["uncovered_files"], expected)
                self.assertEqual(packet.get("workbook_diff"), {"one.xlsx": delta} if mask is None else None)
                self.assertEqual(packet["tables"], "Fallback preview")
                self.assertLessEqual(len(prompt.encode()), 850)
