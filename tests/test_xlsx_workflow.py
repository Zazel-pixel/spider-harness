from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mygalia.harness import Harness, parse
from mygalia.models import RECOVERY_FORMAT, WORK_FORMAT, workbook_format
from mygalia.workspace import Workspace
from mygalia.xlsx_entry import main


class SpreadsheetWorkflowTests(unittest.TestCase):
    def test_frontier_change_and_recovery_use_a_shared_field_for_workbook_edits(self):
        for base in (WORK_FORMAT, RECOVERY_FORMAT):
            with self.subTest(actions=base["schema"]["properties"]["action"]):
                result = workbook_format(base)
                fields = result["schema"]["properties"]["items"]["items"]["properties"]
                self.assertIn("sheet", fields["kind"]["enum"])
                self.assertEqual(fields["cells_json"], {"type": "string"})
                self.assertNotIn("rows_json", fields)
                self.assertNotIn("cells", fields)

    def test_sheet_change_with_per_cell_sheets_uses_single_transaction(self):
        with TemporaryDirectory() as root:
            workspace = Workspace(Path(root))
            cells = [{"sheet": "Data", "cell": "A1", "value": 2},
                     {"sheet": "Totals", "cell": "B1", "formula": "SUM(Data!A1,3)"}]
            action = parse(json.dumps({"action": "change", "items": [
                {"kind": "sheet", "path": "book.xlsx", "cells_json": json.dumps(cells)},
            ]}))
            with patch("mygalia.xlsx.apply_cells", return_value="Updated") as apply:
                self.assertIn("Updated", Harness._tools(workspace, action, workbook_tools=True))
            apply.assert_called_once_with(workspace, "book.xlsx", cells)

            old_cells = [{"cell": "A1", "value": 2}]
            action["items"][0]["cells"] = old_cells
            with patch("mygalia.xlsx.fill_cells", return_value="Updated") as fill:
                self.assertIn("Updated", Harness._tools(workspace, action, workbook_tools=True))
            fill.assert_called_once_with(workspace, "book.xlsx", None, old_cells)

    def test_workbook_transport_rejects_bad_json_and_conflicting_fields(self):
        for fields in ({"cells_json": "{}"}, {"cells_json": []}, {"cells_json": "["},
                       {"cells_json": "[]", "cells": []}, {"cells_json": "[]", "rows_json": "[]"},
                       {"rows_json": "[]", "cells": []}, {"rows_json": "{}"},
                       {"cells_json": '[{"sheet":"A","sheet":"B"}]'}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                parse(json.dumps({"action": "change", "items": [{"kind": "sheet", **fields}]}))

    def test_sheet_change_with_row_groups_uses_one_transaction(self):
        with TemporaryDirectory() as root:
            workspace = Workspace(Path(root))
            groups = [{"sheet": "Data", "start": "A1", "rows": [[2, None]]},
                      {"sheet": "Totals", "start": "B1", "rows": [[{"formula": "SUM(Data!A1,3)"}]]}]
            action = parse(json.dumps({"action": "change", "items": [
                {"kind": "sheet", "path": "book.xlsx", "cells_json": json.dumps(groups)},
            ]}))
            with patch("mygalia.xlsx.apply_rows", return_value="Updated") as apply:
                self.assertIn("Updated", Harness._tools(workspace, action, workbook_tools=True))
            apply.assert_called_once_with(workspace, "book.xlsx", groups)

    def test_worker_entry_apply_preserves_formula_expression(self):
        cells = [{"sheet": "Totals", "cell": "B1", "formula": 'IF(Data!A1<0,"OVER","OK")'}]
        with patch("mygalia.xlsx_entry.apply_cells", return_value="Updated") as apply:
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(main(["apply", "book.xlsx", json.dumps(cells)]), 0)
        self.assertIn("Updated", output.getvalue())
        self.assertEqual(apply.call_args.args[1:], ("book.xlsx", cells))
