from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from io import BytesIO, StringIO, TextIOWrapper
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from xml.etree import ElementTree
from xml.sax.saxutils import quoteattr
from zipfile import ZIP_DEFLATED, ZipFile

from mygalia.workspace import Workspace
from mygalia.xlsx import CELL_PREVIEW_PREFIX, apply_cells, apply_rows, fill_cells, read_sheet
from mygalia.xlsx_entry import main as workbook_cli


_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_DOCUMENT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"
_COMPAT = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_BOOK = "xl/workbook.xml"
_MAIN_SHEET = "xl/worksheets/plan.xml"
_ARCHIVE_SHEET = "xl/worksheets/archive.xml"
_CHAIN = "xl/calcChain.xml"
_SHEET = f"""
<worksheet xmlns="{_MAIN}" xmlns:mc="{_COMPAT}" xmlns:ext="urn:worksheet-extra" mc:Ignorable="ext">
  <dimension ref="A1:D3"/>
  <sheetData>
    <row r="1">
      <c r="A1" t="s"><v>0</v></c>
      <c r="B1" s="2"><f>40+3</f><v>43</v></c>
      <c r="D1" t="inlineStr"><is><t>Original note</t></is></c>
    </row>
    <row r="3">
      <c r="A3" s="4"><v>7</v></c>
      <c r="C3"><f>1+2</f><v>3</v></c>
    </row>
  </sheetData>
  <extLst><ext uri="test"><ext:metadata ext:code="A"/></ext></extLst>
</worksheet>
"""


class SpreadsheetTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.workspace = Workspace(self.root)
        self.book = self.root / "plan.xlsx"
        self._write_workbook()

    def _write_workbook(self, sheets=None, extra=(), *, include_chain=True, sheet_name="Plan & marge"):
        overrides = f"""
        <Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
          <Default Extension="xml" ContentType="application/xml"/>
          <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
          <Override PartName="/{_BOOK}"
                    ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
          <Override PartName="/{_MAIN_SHEET}"
                    ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
          <Override PartName="/{_ARCHIVE_SHEET}"
                    ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
          <Override PartName="/xl/sharedStrings.xml"
                    ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>
          <Override PartName="/xl/styles.xml"
                    ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
        </Types>
        """
        workbook = f"""
        <workbook xmlns="{_MAIN}" xmlns:r="{_DOCUMENT}">
          <sheets>
            <sheet name={quoteattr(sheet_name)} sheetId="1" r:id="main"/>
            <sheet name="Archives" sheetId="2" state="hidden" r:id="archive"/>
          </sheets>
        </workbook>
        """
        relations = f"""
        <Relationships xmlns="{_PACKAGE}">
          <Relationship Id="main" Type="{_DOCUMENT}/worksheet" Target="worksheets/plan.xml"/>
          <Relationship Id="archive" Type="{_DOCUMENT}/worksheet" Target="/{_ARCHIVE_SHEET}"/>
          <Relationship Id="strings" Type="{_DOCUMENT}/sharedStrings" Target="sharedStrings.xml"/>
          <Relationship Id="style" Type="{_DOCUMENT}/styles" Target="styles.xml"/>
          <Relationship Id="unfollowed" Type="{_DOCUMENT}/worksheet"
                        Target="https://invalid.example/nonlocal.xml" TargetMode="External"/>
        </Relationships>
        """
        parts = {
            "[Content_Types].xml": overrides,
            "_rels/.rels": (f'<Relationships xmlns="{_PACKAGE}"><Relationship Id="book" '
                            f'Type="{_DOCUMENT}/officeDocument" Target="{_BOOK}"/></Relationships>'),
            _BOOK: workbook,
            "xl/_rels/workbook.xml.rels": relations,
            _MAIN_SHEET: _SHEET if sheets is None else sheets,
            _ARCHIVE_SHEET: (f'<worksheet xmlns="{_MAIN}"><sheetData><row r="4">'
                             '<c r="F4"><f>2+2</f><v>4</v></c></row></sheetData></worksheet>'),
            "xl/sharedStrings.xml": (f'<sst xmlns="{_MAIN}"><si><r><t>Budget </t></r><r><t>A &amp; B</t></r>'
                                     '<rPh sb="0" eb="1"><t>ignore</t></rPh></si></sst>'),
            "xl/styles.xml": f'<styleSheet xmlns="{_MAIN}"/>',
        }
        if include_chain:
            parts["[Content_Types].xml"] = overrides.replace(
                "</Types>", f'<Override PartName="/{_CHAIN}" '
                'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.calcChain+xml"/></Types>')
            parts["xl/_rels/workbook.xml.rels"] = relations.replace(
                "</Relationships>", f'<Relationship Id="chain" Type="{_DOCUMENT}/calcChain" '
                'Target="calcChain.xml"/></Relationships>')
            parts[_CHAIN] = f'<calcChain xmlns="{_MAIN}"><c r="B1" i="1"/><c r="C3"/><c r="F4" i="2"/></calcChain>'
        with ZipFile(self.book, "w", ZIP_DEFLATED) as package:
            package.comment = b"spreadsheet fixture"
            for name, body in [*parts.items(), *extra]:
                package.writestr(name, body)

    def _read_parts(self):
        with ZipFile(self.book) as package:
            self.assertEqual(package.comment, b"spreadsheet fixture")
            return {name: package.read(name) for name in package.namelist()}

    def _cell(self, parts, address, part=_MAIN_SHEET):
        root = ElementTree.fromstring(parts[part])
        return root.find(f'.//{{{_MAIN}}}c[@r="{address}"]')

    def _formula(self, parts, address, formula, cached, *, kind=None, part=_MAIN_SHEET):
        cell = self._cell(parts, address, part)
        self.assertEqual(cell.get("t"), kind)
        self.assertEqual([child.tag for child in cell], [f"{{{_MAIN}}}f", f"{{{_MAIN}}}v"])
        self.assertEqual(cell[0].text, formula)
        if kind is None:
            self.assertEqual(Decimal(cell[1].text), Decimal(cached))
        else:
            self.assertEqual(cell[1].text, cached)

    def test_reads_shared_strings_formulas_and_sparse_rows_on_selected_sheet(self):
        overview = read_sheet(self.workspace, "plan.xlsx")
        self.assertIn('Worksheets: "Plan & marge", "Archives"', overview)
        self.assertIn('A1="Budget A & B"', overview)
        self.assertIn('B1=formula "40+3"; cached 43', overview)
        self.assertNotIn("ignore", overview)
        self.assertNotIn("Original note", read_sheet(self.workspace, "plan.xlsx", start=2))
        end = read_sheet(self.workspace, "plan.xlsx", sheet="Archives", start=4)
        self.assertIn('F4=formula "2+2"; cached 4', end)
        self.assertIn("No rows at or after", read_sheet(self.workspace, "plan.xlsx", start=10))

    def test_preview_follows_cursors_without_skipping_rows_under_the_byte_limit(self):
        rows = [f'<row r="{row}">' + "".join(
            f'<c r="{column}{row}" t="inlineStr"><is><t>Référence du relevé {row}</t></is></c>'
            for column in "ABCD"
        ) + "</row>" for row in range(1, 25)]
        self._write_workbook(f'<worksheet xmlns="{_MAIN}"><sheetData>{"".join(rows)}</sheetData></worksheet>')

        start = 1
        seen = []
        for _ in rows:
            page = read_sheet(self.workspace, "plan.xlsx", start=start, byte_limit=580)
            self.assertLessEqual(len(page.encode()), 580)
            self.assertNotIn("partially shown", page)
            lines = page.splitlines()[2:]
            continues = lines[-1].startswith("Next start row: ")
            for line in (lines[:-1] if continues else lines):
                row = int(line.partition("=")[0][1:])
                self.assertIn(f'D{row}="Référence du relevé {row}"', line)
                seen.append(row)
            if not continues:
                break
            start = int(lines[-1].removeprefix("Next start row: "))
            self.assertEqual(start, seen[-1] + 1)
        self.assertEqual(seen, list(range(1, 25)))

    def test_partial_row_progresses_with_long_names_and_sparse_rows(self):
        sheet = "Budget — équipe " * 20
        text = "Prévision confirmée " * 20
        source = (f'<worksheet xmlns="{_MAIN}"><sheetData><row r="1048575">'
                  f'<c r="XFD1048575" t="inlineStr"><is><t>{text}</t></is></c></row>'
                  '<row r="1048576"><c r="B1048576"><v>17</v></c><c r="C1048576" t="inlineStr">'
                  '<is><t>Quantité vérifiée</t></is></c></row></sheetData></worksheet>')
        self._write_workbook(source, sheet_name=sheet)

        page = read_sheet(self.workspace, "plan.xlsx", sheet=sheet, byte_limit=128)
        self.assertLessEqual(len(page.encode()), 128)
        self.assertIn("Row 1048575 partially shown", page)
        self.assertTrue(page.endswith("Next start row: 1048576"))
        next_page = read_sheet(self.workspace, "plan.xlsx", sheet=sheet, start=1048576, byte_limit=128)
        self.assertLessEqual(len(next_page.encode()), 128)
        self.assertTrue(next_page.endswith('B1048576=17 | C1048576="Quantité vérifiée"'))

        cell = read_sheet(self.workspace, "plan.xlsx", sheet=sheet, cell="XFD1048575", byte_limit=128)
        self.assertLessEqual(len(cell.encode()), 128)
        self.assertTrue(cell.splitlines()[-1].startswith("XFD1048575=" + CELL_PREVIEW_PREFIX))
        for invalid in (127, True, 128.0):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                read_sheet(self.workspace, "plan.xlsx", byte_limit=invalid)

    def test_exact_cell_preserves_full_formula_and_text_or_marks_excerpt(self):
        common = "SUM(" + "A3," * 35
        formulas = [common + reference + ")" for reference in ("E3", "F3")]
        text = "Prévision définitive " * 15
        fill_cells(self.workspace, "plan.xlsx", "Plan & marge", [{"cell": "D1", "value": text}])
        self.assertTrue(read_sheet(self.workspace, "plan.xlsx", cell="D1").endswith(f'D1="{text}"'))
        overview = read_sheet(self.workspace, "plan.xlsx")
        self.assertIn('D1="Prévision définitive ', overview)
        self.assertIn("Row 1 partially shown", overview)
        exact = []
        for formula in formulas:
            fill_cells(self.workspace, "plan.xlsx", "Plan & marge", [{"cell": "E1", "formula": formula}])
            exact.append(read_sheet(self.workspace, "plan.xlsx", cell="E1").splitlines()[-1])
            self.assertEqual(exact[-1], f'E1=formula "{formula}"; cached 245')
        self.assertNotEqual(*exact)

        for address in ("D1", "E1"):
            cropped = read_sheet(self.workspace, "plan.xlsx", cell=address, byte_limit=145)
            self.assertLessEqual(len(cropped.encode()), 145)
            self.assertTrue(cropped.splitlines()[-1].startswith(address + "=" + CELL_PREVIEW_PREFIX))

    def test_roundtrip_preserves_styles_formulas_namespaces_and_other_parts(self):
        original = self._read_parts()
        os.chmod(self.book, 0o640)
        changes = [
            {"cell": "$A$1", "value": "=2+2"},
            {"cell": "c1", "value": True},
            {"cell": "A3", "value": None},
            {"cell": "E2", "value": -12.5},
            {"cell": "F2", "value": "  Montant _x0041_ &\rcoût  "},
        ]
        result = fill_cells(self.workspace, "plan.xlsx", "Plan & marge", changes)
        self.assertIn("Updated 5 cells", result)
        after = self._read_parts()
        self.assertEqual(original.keys(), after.keys())
        self.assertEqual({name for name in original if original[name] != after[name]}, {_MAIN_SHEET})
        self.assertEqual(self.book.stat().st_mode & 0o777, 0o640)
        sheet = ElementTree.fromstring(after[_MAIN_SHEET])
        namespace = {"s": _MAIN}
        self.assertEqual(sheet.attrib[f"{{{_COMPAT}}}Ignorable"], "ext")
        self.assertIn(b'xmlns:ext="urn:worksheet-extra"', after[_MAIN_SHEET])
        self.assertEqual(sheet.find("s:dimension", namespace).attrib["ref"], "A1:F3")
        rows = sheet.findall("s:sheetData/s:row", namespace)
        self.assertEqual([row.attrib["r"] for row in rows], ["1", "2", "3"])
        self.assertEqual([cell.attrib["r"] for cell in rows[0]], ["A1", "B1", "C1", "D1"])
        cells = {cell.attrib["r"]: cell for row in rows for cell in row}
        self.assertEqual(cells["A1"].attrib["t"], "inlineStr")
        self.assertEqual(cells["A1"].findtext("s:is/s:t", namespaces=namespace), "=2+2")
        self.assertIsNone(cells["A1"].find("s:f", namespace))
        self.assertEqual(cells["B1"].attrib["s"], "2")
        self.assertEqual(cells["B1"].findtext("s:f", namespaces=namespace), "40+3")
        self.assertEqual(cells["A3"].attrib["s"], "4")
        self.assertEqual(len(cells["A3"]), 0)
        self.assertIn("_x005F_x0041_", cells["F2"].findtext("s:is/s:t", namespaces=namespace))
        overview = read_sheet(self.workspace, "plan.xlsx")
        self.assertIn("C1=true", overview)
        self.assertIn("E2=-12.5", overview)
        self.assertIn(r'F2="  Montant _x0041_ &\rcoût  "', overview)

    def test_replacing_a_formula_updates_only_its_chain_entry_and_keeps_style(self):
        before = self._read_parts()
        fill_cells(self.workspace, "plan.xlsx", None, {"B1": 44})
        after = self._read_parts()
        self.assertEqual({name for name in before if before[name] != after[name]}, {_MAIN_SHEET, _CHAIN})
        chain = ElementTree.fromstring(after[_CHAIN])
        self.assertEqual([cell.attrib for cell in chain], [{"r": "C3", "i": "1"}, {"r": "F4", "i": "2"}])
        sheet = ElementTree.fromstring(after[_MAIN_SHEET])
        cell = sheet.find(f'.//{{{_MAIN}}}c[@r="B1"]')
        self.assertEqual(cell.attrib["s"], "2")
        self.assertIsNone(cell.find(f"{{{_MAIN}}}f"))
        self.assertEqual(cell.findtext(f"{{{_MAIN}}}v"), "44")

    def test_atomically_sets_formulas_and_typed_caches_across_worksheets(self):
        self._write_workbook(include_chain=False)
        before = self._read_parts()
        main = "Plan & marge"
        sum_if = 'SUMIFS(Archives!$C$7:$C$9,Archives!$A$7:$A$9,"Open",Archives!$B$7:$B$9,"EUR")'
        check = 'IF(G2>7.5,"Above & alert","Below")'
        label = 'IF(\'plan & marge\'!A1="Budget A & B",SUM(G2,1.25),0)'
        edits = [
            {"sheet": main, "cell": "G2", "formula": "=" + sum_if},
            {"sheet": main, "cell": "H2", "formula": "=" + check},
            {"sheet": main, "cell": "I2", "formula": "=G2>7.5"},
            {"sheet": main, "cell": "J2", "formula": "=" + label},
        ]
        for row, values in ((7, ("Open", "EUR", 8.25)),
                            (8, ("Closed", "EUR", 90)),
                            (9, ("Open", "USD", 100))):
            edits.extend({"sheet": "Archives", "cell": f"{column}{row}", "value": value}
                         for column, value in zip("ABC", values))
        with patch("mygalia.xlsx.os.replace", wraps=os.replace) as replace:
            self.assertEqual(apply_cells(self.workspace, "plan.xlsx", edits),
                             "Updated 13 cells across 2 worksheets")
        self.assertEqual(replace.call_count, 1)
        after = self._read_parts()
        self.assertEqual(before.keys(), after.keys())
        self.assertEqual({name for name in before if before[name] != after[name]}, {_MAIN_SHEET, _ARCHIVE_SHEET})
        self._formula(after, "G2", sum_if, "8.25")
        self._formula(after, "H2", check, "Above & alert", kind="str")
        self._formula(after, "I2", "G2>7.5", "1", kind="b")
        self._formula(after, "J2", label, "9.50")
        self._formula(after, "F4", "2+2", "4", part=_ARCHIVE_SHEET)
        self.assertIn('cached "Above & alert"', read_sheet(self.workspace, "plan.xlsx"))

    def test_calculates_reachable_formula_from_edited_input_without_rewriting_its_cache(self):
        original_sheet = _SHEET.replace("<f>40+3</f>", "<f>A3+3</f>")
        self._write_workbook(sheets=original_sheet)
        before = self._read_parts()
        fill_cells(self.workspace, "plan.xlsx", None, [
            {"cell": "D3", "formula": "=B1+1"},
            {"cell": "A3", "value": 8},
            {"cell": "C3", "value": 0},
            {"cell": "D4", "formula": "=B4"},
        ])
        after = self._read_parts()
        self.assertEqual({name for name in before if before[name] != after[name]}, {_MAIN_SHEET, _CHAIN})
        self._formula(after, "D3", "B1+1", "12")
        self._formula(after, "D4", "B4", "0")
        self._formula(after, "B1", "A3+3", "43")
        self.assertEqual(self._cell(after, "B1").get("s"), "2")
        chain = ElementTree.fromstring(after[_CHAIN])
        self.assertEqual([cell.attrib for cell in chain],
                         [{"r": "B1", "i": "1"}, {"r": "F4", "i": "2"},
                          {"r": "D3", "i": "1"}, {"r": "D4", "i": "1"}])

    def test_rejects_invalid_multisheet_transaction_without_any_write(self):
        original_sheet = _SHEET.replace("</sheetData>", '</sheetData><mergeCells count="1"><mergeCell ref="K1:L1"/></mergeCells>')
        self._write_workbook(sheets=original_sheet)
        before = self.book.read_bytes()
        value = {"sheet": "Archives", "cell": "G4", "value": 7}
        cases = [
            ([value, {"sheet": "Plan & marge", "cell": "L1", "formula": "=1"}], "top-left"),
            ([value, {"sheet": "No such sheet", "cell": "F4", "formula": "=1"}], "Unknown worksheet"),
            ([value, {"sheet": "Archives", "cell": "$g$4", "formula": "=1"}], "more than once"),
            ([value, {"sheet": "Archives", "cell": "G5", "formula": "=Missing!A1"}], "Unknown or ambiguous"),
            ([value, {"sheet": "Archives", "cell": "G5", "formula": "=1", "value": 1}], "either value or formula"),
            ([{"sheet": "Archives", "cell": "G5", "formula": "='Plan & marge'!G5"},
              {"sheet": "Plan & marge", "cell": "G5", "formula": "=Archives!G5"}], "Circular"),
            ([value] * 97, "1 and 96"),
        ]
        for edits, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                apply_cells(self.workspace, "plan.xlsx", edits)
            self.assertEqual(self.book.read_bytes(), before)
            self.assertEqual(list(self.root.iterdir()), [self.book])

    def test_batch_counts_formula_reads_even_when_references_are_cached(self):
        before = self.book.read_bytes()
        edits = [
            {"sheet": "Archives", "cell": "G4", "formula": "=F4+F4"},
            {"sheet": "Archives", "cell": "H4", "formula": "=F4+F4"},
        ]
        with patch("mygalia.xlsx._FORMULA_READS", 3), self.assertRaisesRegex(ValueError, "read budget"):
            apply_cells(self.workspace, "plan.xlsx", edits)
        self.assertEqual(self.book.read_bytes(), before)

    def test_batch_accepts_more_cells_than_single_sheet_fill(self):
        edits = [{"sheet": "Plan & marge", "cell": "G2", "formula": "=SUM(Archives!A10:A49)"}]
        edits.extend({"sheet": "Archives", "cell": f"A{row}", "value": row}
                     for row in range(10, 50))
        result = apply_cells(self.workspace, "plan.xlsx", edits)
        self.assertEqual(result, "Updated 41 cells across 2 worksheets")
        self._formula(self._read_parts(), "G2", "SUM(Archives!A10:A49)", "1180")

    def test_row_groups_from_stdin_preserve_literal_types_and_calculate_caches(self):
        groups = [
            {"sheet": "Plan & marge", "start": "$B$1",
             "rows": [[42, {"formula": "B1+Archives!H4"}, None], ["=literal", True]]},
            {"sheet": "Archives", "start": "H4", "rows": [[6]]},
        ]
        before = self._read_parts()
        payload = json.dumps(groups).encode()
        with (TextIOWrapper(BytesIO(payload), encoding="utf-8") as incoming,
              patch("mygalia.xlsx_entry.sys.stdin", incoming),
              patch("mygalia.xlsx_entry.Path.cwd", return_value=self.root),
              patch("mygalia.xlsx.os.replace", wraps=os.replace) as replace,
              redirect_stdout(StringIO()) as output):
            self.assertEqual(workbook_cli(["apply-rows", "plan.xlsx", "-"]), 0)
        self.assertIn("Updated 6 cells across 2 worksheets", output.getvalue())
        self.assertEqual(replace.call_count, 1)
        after = self._read_parts()
        self.assertEqual(before.keys(), after.keys())
        self.assertEqual({name for name in before if before[name] != after[name]}, {_MAIN_SHEET, _ARCHIVE_SHEET, _CHAIN})
        self.assertEqual(self._cell(after, "B1").get("s"), "2")
        self._formula(after, "C1", "B1+Archives!H4", "48")
        self.assertEqual(len(self._cell(after, "D1")), 0)
        self.assertEqual(self._cell(after, "B2").findtext(f"{{{_MAIN}}}is/{{{_MAIN}}}t"), "=literal")
        self.assertEqual(self._cell(after, "C2").get("t"), "b")
        self._formula(after, "F4", "2+2", "4", part=_ARCHIVE_SHEET)

    def test_invalid_row_batch_leaves_workbook_unchanged(self):
        first = {"sheet": "Plan & marge", "start": "A2", "rows": [[5]]}
        before = self.book.read_bytes()
        rejected = (
            ([first, {"sheet": "Archives", "start": "F4", "rows": [[{"formula": "F4+1"}]]}], "Circular"),
            ([first, {**first, "start": "$a$2"}], "more than once"),
            ([first, {**first, "start": "XFD1", "rows": [[0, 0]]}], "worksheet or batch"),
            ([first, {**first, "start": "A1048576", "rows": [[0], [0]]}], "worksheet or batch"),
            ([first, {**first, "rows": [[1] * 96]}], "worksheet or batch"),
            ([first, {**first, "rows": [[{"formula": "1", "cache": 1}]]}], "only a formula"),
            ([first] * 17, "1 and 16"),
        )
        for groups, message in rejected:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                apply_rows(self.workspace, "plan.xlsx", groups)
            self.assertEqual(self.book.read_bytes(), before)
            self.assertEqual(list(self.root.iterdir()), [self.book])

    def test_row_cli_rejects_oversized_and_ambiguous_json(self):
        before = self.book.read_bytes()
        errors = (
            ("-", b" " * (64 * 1024 + 1), "64 KiB"),
            (" " * (64 * 1024 + 1), b"", "64 KiB"),
            ('[{"sheet":"A","sheet":"B","start":"A1","rows":[[1]]}]', b"", "Duplicate JSON field"),
        )
        for argument, payload, message in errors:
            with (self.subTest(message=message),
                  TextIOWrapper(BytesIO(payload), encoding="utf-8") as incoming,
                  patch("mygalia.xlsx_entry.sys.stdin", incoming),
                  patch("mygalia.xlsx_entry.Path.cwd", return_value=self.root),
                  redirect_stderr(StringIO()) as error,
                  self.assertRaises(SystemExit) as exited):
                workbook_cli(["apply-rows", "plan.xlsx", argument])
            self.assertEqual(exited.exception.code, 2)
            self.assertIn(message, error.getvalue())
            self.assertEqual(self.book.read_bytes(), before)

    def test_rejects_malformed_numeric_dependency_atomically(self):
        malformed = "1e" + "9" * 80
        self._write_workbook(sheets=_SHEET.replace("<v>7</v>", f"<v>{malformed}</v>"))
        before = self.book.read_bytes()
        edits = [
            {"sheet": "Archives", "cell": "J9", "value": 7},
            {"sheet": "Plan & marge", "cell": "B3", "formula": "=A3+1"},
        ]
        with self.assertRaisesRegex(ValueError, "Invalid XLSX numeric input"):
            apply_cells(self.workspace, "plan.xlsx", edits)
        self.assertEqual(self.book.read_bytes(), before)

    def test_invalid_cells_and_failed_replacement_leave_original_unchanged(self):
        before = self.book.read_bytes()
        invalid = (
            {"A0": 1},
            {"XFE1": 1},
            {"A1048577": 1},
            {"A1": float("inf")},
            {"A1": 1000_000_000_000_000},
            {"A1": "text\x01"},
            {"A1": "é" * 2049},
            {"A1": ["not a cell value"]},
            {f"A{i}": i for i in range(1, 34)},
            [{"cell": "a1", "value": 2}, {"cell": "$A$1", "value": 3}],
        )
        for update in invalid:
            with self.subTest(update=repr(update)[:80]), self.assertRaises(ValueError):
                fill_cells(self.workspace, "plan.xlsx", None, update)
            self.assertEqual(self.book.read_bytes(), before)
        with self.assertRaisesRegex(ValueError, "Unknown worksheet"):
            fill_cells(self.workspace, "plan.xlsx", "Missing", {"A1": "x"})
        with patch("mygalia.xlsx.os.replace", side_effect=PermissionError("read only")):
            with self.assertRaises(PermissionError):
                fill_cells(self.workspace, "plan.xlsx", None, {"A1": "x"})
        self.assertEqual(self.book.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [self.book])

    def test_guard_rejects_merges_ranged_formulas_escaping_paths_and_unsafe_entries(self):
        ranges = _SHEET.replace(
            "</sheetData>",
            '<row r="5"><c r="H5"><f t="array" ref="H5:I6">42</f><v>42</v></c></row></sheetData>'
            '<mergeCells count="1"><mergeCell ref="K1:L1"/></mergeCells>',
        )
        self._write_workbook(sheets=ranges)
        before = self.book.read_bytes()
        with self.assertRaisesRegex(ValueError, "top-left"):
            fill_cells(self.workspace, "plan.xlsx", None, {"L1": "x"})
        with self.assertRaisesRegex(ValueError, "array"):
            fill_cells(self.workspace, "plan.xlsx", None, {"I6": 3})
        self.assertEqual(self.book.read_bytes(), before)
        with self.assertRaises(ValueError):
            read_sheet(self.workspace, "../plan.xlsx")
        alias = self.root / "alias.xlsx"
        alias.symlink_to(self.book)
        with self.assertRaisesRegex(ValueError, "Symlinks"):
            read_sheet(self.workspace, "alias.xlsx")
        self._write_workbook(extra=[("../outside.xml", "untrusted archive member")])
        with self.assertRaisesRegex(ValueError, "unsafe"):
            read_sheet(self.workspace, "plan.xlsx")
        self._write_workbook(sheets="<!DOCTYPE worksheet>" + _SHEET)
        with self.assertRaisesRegex(ValueError, "doctype"):
            read_sheet(self.workspace, "plan.xlsx")
