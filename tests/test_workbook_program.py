import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

import test_xlsx as fixture

from mygalia import workbook_program
from mygalia.records_runtime import run_records_program
from mygalia.sandbox import CommandResult
from mygalia.workspace import Workspace


_SHEET = f"""<worksheet xmlns="{fixture._MAIN}"><sheetData>
  <row r="1">
    <c r="A1" t="s"><v>0</v></c>
    <c r="B1" t="str"><v>Effective timestamp</v></c>
    <c r="C1" t="inlineStr"><is><t>Exact amount</t></is></c>
    <c r="D1" t="str"><v>Approved</v></c>
  </row>
  <row r="2">
    <c r="A2" t="str"><v>PRIVATE-RECORD-708</v></c>
    <c r="B2" t="d"><v>2032-01-02T03:04:05Z</v></c>
    <c r="C2"><v>123456789012345.6789</v></c>
    <c r="D2" t="b"><v>1</v></c>
    <c r="E2"><f>3+4</f><v>7</v></c>
    <c r="F2" t="str"><f>"cache"</f></c>
  </row>
  <row r="5"><c r="A5" t="str"><v>PRIVATE-LAST-751</v></c><c r="D5" t="e"><v>#N/A</v></c></row>
</sheetData></worksheet>"""


class WorkbookProgramTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.workspace = Workspace(self.root)
        self.book = self.root / "plan.xlsx"
        self.write_fixture()
        self.source = self.root / "events.csv"
        self.source.write_text("identifier,revision\nPRIVATE-CSV-004,0002\n")
        self.config = self.root / "config.json"
        self.config.write_text('{"precision": 9007199254740992.1, "metadata": [true, null, 2.5]}\n')
        self.policy = self.root / "workflow.md"
        self.policy.write_bytes("Treat dates as effective times.\r\nPreserve the other sheets.\r\n".encode())
        self.scope = {
            "workbook": self.book.name,
            "sheets": ["Plan & marge"],
            "inputs": [self.source.name, self.config.name],
            "policies": [self.policy.name],
            "targets": [{"sheet": "Archives", "range": "$b$2:C3"}],
            "header_rows": {"Plan & marge": 1},
        }

    def write_fixture(self, sheet=_SHEET):
        fixture.SpreadsheetTests._write_workbook(self, sheets=sheet, include_chain=False)

    def prepare(self, **changes):
        scope = workbook_program.parse_workbook_program_scope(json.dumps(self.scope | changes))
        return workbook_program.prepare_workbook_program(self.workspace, scope, "Review the workbook.")

    def reconciliation_scope(self):
        worksheet_keys = f"{self.book.name}::Plan & marge"
        source_fields = {"reference": "identifier", "revision": "version", "captured": "published", "month": "period",
                         "service": "center", "account": "code", "status": "state", "amount": "whole_units"}
        sheet_fields = dict(zip(source_fields, "ABCDEFGH", strict=True))
        header = "".join(f'<c r="{letter}1" t="str"><v>{name}</v></c>' for name, letter in sheet_fields.items())
        self.write_fixture(f'<worksheet xmlns="{fixture._MAIN}"><sheetData><row r="1">{header}</row>'
                           '<row r="4"><c r="A4" t="str"><v>PRIVATE-RECONCILIATION</v></c>'
                           '<c r="E4" t="str"><v>Unit A</v></c><c r="F4" t="str"><v>0007</v></c>'
                           '<c r="H4"><v>81</v></c></row></sheetData></worksheet>')
        self.source.write_text(",".join(source_fields.values()) + "\nT9,1,2039-03-05,2039-03,Unit A,0007,yes,2\n")
        self.config.write_text('{"period":"2039-03","until":"2039-03-06","plus":"yes","minus":"retour"}')
        self.scope["targets"] = [{"sheet": "Archives", "range": address} for address in ("C2:G3", "J4:K5", "J7:J9")]
        return {
            "sources": [{"table": self.source.name, "columns": source_fields},
                        {"table": worksheet_keys, "columns": sheet_fields}],
            "parameters": {"table": self.config.name, "columns": {"month": "period", "cutoff": "until",
                                                                       "charge_status": "plus", "credit_status": "minus"}},
            "envelopes": {"table": worksheet_keys, "columns": {"service": "E", "account": "F", "cap": "H"}},
            "detail": {"sheet": "Archives", "start": "$c$2"},
            "summary": {"sheet": "Archives", "start": "j4", "diagnostics": "$j$7"},
            "labels": {"over": "LOCAL-OVER", "ok": "LOCAL-OK"},
        }

    def test_exact_complete_private_tables_and_prompt_schema(self):
        before = self.workspace.snapshot()
        plan = self.prepare()
        self.assertEqual(self.workspace.snapshot(), before)
        self.assertEqual(plan.workbook, self.book.name)
        self.assertIsNone(plan.reconciliation)
        self.assertEqual(plan.outputs, (self.book.name,))
        self.assertEqual(plan.targets, {"Archives": ((2, 2, 3, 3),)})
        self.assertEqual({name: digest for name, (digest, _) in plan.fingerprints.items()}, before)
        sheet = self.book.name + "::Plan & marge"
        self.assertEqual([row["_row"] for row in plan.inputs[sheet]], [2, 5])
        self.assertEqual(plan.inputs[sheet][0], {
            "_row": 2, "A": "PRIVATE-RECORD-708", "B": "2032-01-02T03:04:05Z",
            "C": "123456789012345.6789", "D": True, "E": 7,
        })
        self.assertEqual(plan.inputs[sheet][-1]["D"], "#N/A")
        self.assertEqual(plan.inputs[self.source.name], [{"identifier": "PRIVATE-CSV-004", "revision": "0002"}])
        self.assertEqual(plan.inputs[self.config.name], [{"precision": "9007199254740992.1",
                                                        "metadata": [True, None, "2.5"]}])
        self.assertNotIn("PRIVATE-", plan.prompt)
        self.assertNotIn("2032-01-02", plan.prompt)
        self.assertNotIn("123456789012345.6789", plan.prompt)
        self.assertNotIn("9007199254740992.1", plan.prompt)
        self.assertNotIn("3+4", plan.prompt)
        schema = json.loads(plan.prompt.split("allowed workbook targets:\n", 1)[1].split("\n\n", 1)[0])
        columns = schema["tables"][sheet]["columns"]
        self.assertEqual(columns["A"]["label"], "Budget A & B")
        self.assertEqual(columns["B"]["types"], ["iso-datetime"])
        self.assertEqual(columns["E"], {"cached_formula": True, "types": ["integer"]})
        self.assertEqual(columns["F"], {"types": ["blank"], "uncached_formula": True})
        self.assertEqual(json.loads(plan.prompt.splitlines()[-1])[self.policy.name].encode(), self.policy.read_bytes())

        source = "result = {'groups': [{'sheet': 'Archives', 'start': 'B2', 'rows': [[1]]}]}"
        sandbox = Mock()
        sandbox.run.return_value = CommandResult(0, '{"groups":[]}')
        run_records_program(sandbox, source, plan.inputs, result_kind="workbook")
        wire = sandbox.run.call_args.kwargs["input_text"]
        self.assertEqual(json.loads(wire), {"program": source, "inputs": plan.inputs, "result_kind": "workbook"})

    def test_prepares_reconciliation_without_publishing_its_values(self):
        block = self.reconciliation_scope()
        baseline = self.workspace.snapshot()
        plan = self.prepare(reconciliation=block)
        self.assertEqual(plan.reconciliation, block | {
            "detail": {"sheet": "Archives", "start": "C2"},
            "summary": {"sheet": "Archives", "start": "J4", "diagnostics": "J7"},
        })
        self.assertEqual(self.workspace.snapshot(), baseline)
        self.assertEqual(plan.inputs[block["envelopes"]["table"]][0]["_row"], 4)
        self.assertEqual(plan.inputs[block["envelopes"]["table"]][0]["F"], "0007")
        self.assertEqual(plan.prompt, self.prepare().prompt)
        for value in ("PRIVATE-RECONCILIATION", "LOCAL-OVER", "LOCAL-OK", "2039-03-06"):
            self.assertNotIn(value, plan.prompt)

    def test_reconciliation_rejects_bad_tables_columns_and_output_anchors(self):
        block = self.reconciliation_scope()
        workbook_source = block["sources"][1]
        cases = (
            ({"sources": []}, "nonempty list"),
            ({"sources": [workbook_source, workbook_source]}, "must be distinct"),
            ({"sources": [workbook_source | {"table": "NOT-DECLARED"}]}, "reference a declared table"),
            ({"sources": [workbook_source | {"columns": {"reference": "A"}}]}, "requires all declared column roles"),
            ({"sources": [workbook_source | {"columns": workbook_source["columns"] | {"reference": "_row"}}]},
             "worksheet row metadata"),
            ({"parameters": block["parameters"] | {"table": self.policy.name}}, "reference a declared table"),
            ({"envelopes": block["envelopes"] | {"table": self.source.name}}, "reference a declared worksheet"),
            ({"envelopes": block["envelopes"] | {"columns": {"service": "E", "account": "F", "cap": "I"}}},
             "column is missing"),
            ({"detail": {"sheet": "Archives", "start": "C2:D2"}}, "require an A1 start cell"),
            ({"detail": {"sheet": "Missing", "start": "C2"}}, "fit declared targets"),
            ({"detail": {"sheet": "Archives", "start": "D2"}}, "fit declared targets"),
            ({"summary": block["summary"] | {"start": "K4"}}, "fit declared targets"),
            ({"summary": block["summary"] | {"diagnostics": "J8"}}, "fit declared targets"),
            ({"summary": block["summary"] | {"start": "C2"}}, "must not overlap"),
            ({"labels": {"over": "red", "ok": "red"}}, "must be distinct"),
            ({"labels": {"over": "red\ntext", "ok": "fine"}}, "single-line schema labels"),
            ({"additional": None}, "requires sources"),
        )
        for changes, error in cases:
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, error) as rejected:
                self.prepare(reconciliation=block | changes)
            self.assertNotIn("NOT-DECLARED", str(rejected.exception))

    def test_reconciliation_columns_are_checked_when_tables_are_loaded(self):
        block = self.reconciliation_scope()
        block["parameters"]["columns"]["cutoff"] = "missing"
        normalized = workbook_program.parse_workbook_program_scope(json.dumps(self.scope | {"reconciliation": block}))
        self.assertEqual(normalized["reconciliation"]["parameters"]["columns"]["cutoff"], "missing")
        with self.assertRaisesRegex(ValueError, "column is missing"):
            workbook_program.prepare_workbook_program(self.workspace, normalized, "Review the workbook.")

    def test_header_rows_require_explicit_literal_cells(self):
        first_record = _SHEET.replace('r="A1" t="s"><v>0', 'r="A1" t="str"><v>PRIVATE-FIRST-991')
        self.write_fixture(first_record)
        plan = self.prepare(header_rows={})
        self.assertIn("PRIVATE-FIRST-991", str(plan.inputs))
        self.assertNotIn("PRIVATE-FIRST-991", plan.prompt)
        with self.assertRaisesRegex(ValueError, "literal text"):
            self.prepare(header_rows={"Plan & marge": 2})
        with self.assertRaisesRegex(ValueError, "literal text"):
            self.prepare(header_rows={"Plan & marge": 4})

    def test_numeric_date_display_does_not_change_raw_cell_type(self):
        self.write_fixture(_SHEET.replace('r="B2" t="d"><v>2032-01-02T03:04:05Z',
                                          'r="B2" s="5"><v>48216.5'))
        plan = self.prepare()
        self.assertEqual(plan.inputs["plan.xlsx::Plan & marge"][0]["B"], "48216.5")
        self.assertIn('"label":"Effective timestamp","types":["decimal-text"]', plan.prompt)
        invalid = _SHEET.replace("2032-01-02T03:04:05Z", "2032-02-31T03:04:05Z")
        self.write_fixture(invalid)
        with self.assertRaisesRegex(ValueError, "Invalid XLSX ISO date"):
            self.prepare()

    def test_rejects_bad_scope_and_unknown_worksheet_names(self):
        scopes = (
            {"inputs": [self.source.name, self.source.name]}, {"inputs": ["tests/input.csv"]},
            {"workbook": "secret.xlsx"}, {"workbook": "../other.xlsx"},
            {"header_rows": {"Plan & marge": True}}, {"sheets": ["Missing"]},
            {"targets": [{"sheet": "Missing", "range": "B3"}]},
            {"targets": [{"sheet": "Archives", "range": "B3:"}]},
            {"targets": [{"sheet": "Archives", "range": "A1:A97"}]},
            {"targets": [{"sheet": "Archives", "range": "A1:B2"}, {"sheet": "Archives", "range": "B2"}]},
        )
        for changes in scopes:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.prepare(**changes)

    def test_protected_merged_and_array_cells_cannot_be_targets(self):
        cases = (
            (_SHEET.replace("</sheetData>", '</sheetData><sheetProtection sheet="1"/>'), "A2", "protected"),
            (_SHEET.replace("</sheetData>", '</sheetData><mergeCells><mergeCell ref="A2:B2"/></mergeCells>'),
             "B2", "merged"),
            (_SHEET.replace("<f>3+4", '<f t="array" ref="E2:F2">3+4'), "F2", "array"),
        )
        for sheet, address, reason in cases:
            self.write_fixture(sheet)
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                self.prepare(targets=[{"sheet": "Plan & marge", "range": address}])

    def test_rejects_bad_source_encoding_content_links_and_wire_size(self):
        original = self.source.read_bytes()
        original_config = self.config.read_bytes()
        self.source.write_bytes(b"column\n\xff\n")
        with self.assertRaisesRegex(ValueError, "UTF-8"):
            self.prepare()
        self.source.write_text("text\n" + ("x" * 5100 + "\n") * 11)
        with self.assertRaisesRegex(ValueError, "wire limit"):
            self.prepare()
        self.source.write_bytes(original)
        self.config.write_text('{"invalid": {"nested": true}}')
        with self.assertRaisesRegex(ValueError, "must be scalars"):
            self.prepare()
        self.config.write_bytes(original_config)
        link = self.root / "alias.csv"
        link.symlink_to(self.source)
        with self.assertRaisesRegex(ValueError, "Symlinks"):
            self.prepare(inputs=[link.name])
        link.unlink()
        os.link(self.source, link)
        with self.assertRaisesRegex(ValueError, "hard link"):
            self.prepare(inputs=[link.name])
