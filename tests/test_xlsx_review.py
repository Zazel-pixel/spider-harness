from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from xml.sax.saxutils import quoteattr
from zipfile import ZIP_DEFLATED, ZipFile

from mygalia.workspace import Workspace
from mygalia.xlsx import snapshot_workbook, workbook_delta


_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_DOCUMENT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"


class WorkbookReviewTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.workspace = Workspace(self.root)

    def _snapshot(self, sheets, *, styles="", name="review.xlsx"):
        references = []
        relations = [f'<Relationship Id="strings" Type="{_DOCUMENT}/sharedStrings" Target="sharedStrings.xml"/>']
        parts = {
            "xl/sharedStrings.xml": f'<sst xmlns="{_MAIN}"><si><t>same text</t></si></sst>',
            "xl/styles.xml": f'<styleSheet xmlns="{_MAIN}">{styles}</styleSheet>',
        }
        for index, (sheet, rows) in enumerate(sheets.items(), start=1):
            part = f"worksheets/s{index}.xml"
            references.append(f'<sheet name={quoteattr(sheet)} sheetId="{index}" r:id="r{index}"/>')
            relations.append(f'<Relationship Id="r{index}" Type="{_DOCUMENT}/worksheet" Target="{part}"/>')
            parts[f"xl/{part}"] = f'<worksheet xmlns="{_MAIN}"><sheetData>{rows}</sheetData></worksheet>'
        parts["xl/workbook.xml"] = (f'<workbook xmlns="{_MAIN}" xmlns:r="{_DOCUMENT}">'
                                    f'<sheets>{"".join(references)}</sheets></workbook>')
        parts["xl/_rels/workbook.xml.rels"] = f'<Relationships xmlns="{_PACKAGE}">{"".join(relations)}</Relationships>'
        with ZipFile(self.root / name, "w", ZIP_DEFLATED) as book:
            for path, data in parts.items():
                book.writestr(path, data)
        return snapshot_workbook(self.workspace, name)

    def test_exact_formulas_caches_and_semantic_values_in_all_sheets(self):
        before = self._snapshot({
            "Alpha": '''
                <row r="2">
                  <c r="A2" t="s"><v>0</v></c>
                  <c r="B2"><v>0</v></c>
                  <c r="C2"><f>A8+3</f><v>4.50</v></c>
                  <c r="D2" t="str"><f>IF(A8&lt;0,"low","high")</f><v>low</v></c>
                  <c r="E2" t="b"><v>0</v></c>
                  <c r="G2"/>
                </row>
                <row r="10"><c r="B10"><v>50</v></c></row>
            ''',
            "West & coast": '<row r="1"><c r="A1"><f t="shared" si="4"/></c></row>',
        })
        after = self._snapshot({
            "West & coast": '<row r="1"><c r="A1"><f t="shared" si="5"/><v/></c></row>',
            "Alpha": '''
                <row r="2">
                  <c r="A2" s="4" t="inlineStr"><is><r><t>same </t></r><r><t>text</t></r></is></c>
                  <c r="B2"><v>2.75</v></c>
                  <c r="C2"><f>A8+3</f><v>6.00</v></c>
                  <c r="D2" t="str"><f>IF(A8&lt;0,"low","high")</f><v>high</v></c>
                  <c r="E2" t="b"><v>1</v></c>
                  <c r="F2"/>
                </row>
                <row r="10"><c r="B10"><v>70</v></c></row>
            ''',
        }, name="updated.xlsx")
        delta = workbook_delta(before, after)
        self.assertIn("Workbook metadata is outside this comparison", delta)
        self.assertNotIn('"Alpha"!A2', delta)
        self.assertIn('"Alpha"!C2 formula "=A8+3" [cache 4.50] -> formula "=A8+3" [cache 6.00]', delta)
        self.assertIn('[cache "low"] -> formula ', delta)
        self.assertIn('[cache "high"]', delta)
        self.assertIn('"West & coast"!A1 formula "=" {"si":"4","t":"shared"} [cache (uncached)]', delta)
        self.assertIn('formula "=" {"si":"5","t":"shared"} [cache (blank)]', delta)
        self.assertIn('"Alpha"!E2 false -> true', delta)
        self.assertIn('"Alpha"!F2 (absent) -> (blank)', delta)
        self.assertIn('"Alpha"!G2 (blank) -> (absent)', delta)
        self.assertLess(delta.index('"West & coast"!A1'), delta.index('"Alpha"!B2'))
        self.assertLess(delta.index('"Alpha"!B2'), delta.index('"Alpha"!B10'))
        self.assertEqual(delta, workbook_delta(before, after))

    def test_reports_worksheet_creation_and_deletion_even_for_empty_sheets(self):
        before = self._snapshot({"Old": "", "Stable": ""})
        after = self._snapshot({"New": '<row r="7"><c r="A7" t="e"><f>1/0</f><v>#DIV/0!</v></c></row>',
                                "Stable": ""})
        delta = workbook_delta(before, after)
        self.assertIn('Added worksheet "New"', delta)
        self.assertIn('Removed worksheet "Old"', delta)
        self.assertIn('"New"!A7 (absent) -> formula "=1/0" [cache error "#DIV/0!"]', delta)
        self.assertIn('Added worksheet "Stable"', workbook_delta(None, after))
        self.assertIn('Removed worksheet "Stable"', workbook_delta(before, None))

    def test_ignores_metadata_only_writes_and_does_not_compare_formulas_by_execution(self):
        sheets = {"Fixtures": '<row r="1"><c r="A1"><f>1/0</f><v>3</v></c></row>'}
        before = self._snapshot(sheets, styles="<cellXfs/>")
        after = self._snapshot(sheets, styles="<fonts/>")
        self.assertTrue(workbook_delta(before, after).startswith("No XLSX cell or formula changes detected."))

    def test_rejects_unavailable_or_partial_review_evidence(self):
        sheets = {"North": '<row r="2"><c r="A2"><v>23</v></c><c r="B2"><v>44</v></c></row>'}
        for limit, error in (("_REVIEW_CELLS", "cell count"), ("_REVIEW_XML_BYTES", "worksheet XML"),
                             ("_REVIEW_VALUE_BYTES", "cell value size")):
            with self.subTest(limit=limit), patch(f"mygalia.xlsx.{limit}", 1):
                with self.assertRaisesRegex(ValueError, error):
                    self._snapshot(sheets)
        before = self._snapshot(sheets)
        with patch("mygalia.xlsx._REVIEW_DIFF_BYTES", 100), self.assertRaisesRegex(ValueError, "Complete XLSX"):
            workbook_delta(None, before)


if __name__ == "__main__":
    unittest.main()
