from hashlib import sha256
import json
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from mygalia.bancs.enterprise_cases import ENTERPRISE_CASES
from mygalia import workbook_program_apply as adoption
from mygalia.workspace import Workspace
from mygalia.xlsx import read_sheet


class WorkbookProgramAdoptionTests(unittest.TestCase):
    workbook = "out/budget.xlsx"
    policy = "policy.md"

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = Workspace(self.root)
        self.book = self.root / self.workbook
        self.book.parent.mkdir()
        case = next(case for case in ENTERPRISE_CASES if case.slug == "biz-xlsx-budget")
        self.original = case.sources()[self.workbook]
        self.book.write_bytes(self.original)
        self.book.chmod(0o640)
        self.rules = self.root / self.policy
        self.rules.write_text("Budget revisions")
        self.prepared = SimpleNamespace(
            workbook=self.workbook,
            outputs=(self.workbook,),
            targets={"Budget": ((5, 5, 5, 5), (7, 5, 8, 6))},
            fingerprints={path: self.fingerprint(self.root / path) for path in (self.workbook, self.policy)},
        )
        self.reply = self.proposal(self.group("E5", [[{"formula": "B4-100"}]]))

    @staticmethod
    def fingerprint(path):
        return sha256(path.read_bytes()).hexdigest(), stat.S_IMODE(path.stat().st_mode)

    @staticmethod
    def proposal(*groups):
        return json.dumps({"groups": groups})

    @staticmethod
    def group(start, rows, sheet="Budget"):
        return {"sheet": sheet, "start": start, "rows": rows}

    def apply(self, reply, verify):
        return adoption.apply_workbook_program(self.workspace, self.prepared, reply, verify)

    def assert_original(self):
        self.assertEqual(self.book.read_bytes(), self.original)
        self.assertEqual(stat.S_IMODE(self.book.stat().st_mode), 0o640)
        self.assertEqual(sorted(self.book.parent.iterdir()), [self.book])

    def assert_proposal(self):
        self.assertIn('E5=formula "B4-100"; cached 29900',
                      read_sheet(self.workspace, self.workbook, sheet="Budget", cell="E5"))
        self.assertEqual(stat.S_IMODE(self.book.stat().st_mode), 0o640)

    def test_scoped_xlsx_edit_builds_off_workspace_and_publishes_formula_cache(self):
        original_editor = adoption.apply_rows

        def editor(staged, *arguments):
            self.assertNotEqual(staged.root, self.root)
            self.assert_original()
            return original_editor(staged, *arguments)

        def verify():
            self.assert_proposal()
            return {"code": 0}

        with patch.object(adoption, "apply_rows", side_effect=editor):
            result = self.apply(self.reply, verify)
        self.assertEqual(result, adoption.WorkbookProgramApplied(groups=1, cells=1))
        self.assert_proposal()
        self.assertEqual(self.rules.read_text(), "Budget revisions")

    def test_rejection_restores_exact_bytes_and_mode_without_oracle_data(self):
        def verify():
            self.assert_proposal()
            return {"code": 1, "output": "private sheet or customer value"}

        with self.assertRaises(adoption.WorkbookProgramRejected) as rejected:
            self.apply(self.reply, verify)
        self.assertEqual(rejected.exception.reason, "oracle_rejected")
        self.assertEqual(rejected.exception.oracle_code, 1)
        self.assertNotIn("private", rejected.exception.hint)
        self.assert_original()

    def test_declared_calculation_rejects_partial_output_before_writing(self):
        verify = Mock()
        with self.assertRaises(adoption.WorkbookProgramRejected) as rejected:
            adoption.apply_workbook_program(self.workspace, self.prepared, self.reply, verify, require_all_targets=True)
        self.assertEqual(rejected.exception.reason, "proposal_incomplete")
        verify.assert_not_called()
        self.assert_original()

    def test_unusable_oracle_results_restore_the_original(self):
        for verify in (Mock(return_value={"code": False}), Mock(return_value={}),
                       Mock(side_effect=RuntimeError("private check detail"))):
            with self.subTest(verify=verify), self.assertRaises(adoption.WorkbookProgramRejected) as rejected:
                self.apply(self.reply, verify)
            self.assertEqual(rejected.exception.reason, "oracle_failed")
            self.assertIsNone(rejected.exception.oracle_code)
            self.assert_original()

    def test_untrusted_reply_is_rejected_before_publication(self):
        verify = Mock()
        invalid = [
            ('{"groups":[],"groups":[]}', "proposal_json"),
            ('{"groups":NaN}', "proposal_json"),
            ('{"groups":[],' + '"private":"' + 'é' * 33_000 + '"}', "proposal_size"),
            ('{"groups":[],"path":"somewhere.xlsx"}', "proposal_shape"),
            (self.proposal(self.group("A0", [[1]])), "proposal_shape"),
            (self.proposal(self.group("E5", [[1]], sheet="Another")), "proposal_scope"),
            (self.proposal(self.group("E5", [[1, 2]])), "proposal_scope"),
            (self.proposal(self.group("E7", [[0], [1]]), self.group("$e$8", [[2]])), "proposal_overlap"),
            (self.proposal(self.group("E5", [[0] * 97])), "proposal_limit"),
            (self.proposal(*[self.group("E5", [[0]])] * 17), "proposal_limit"),
            (self.proposal(self.group("E5", [[{"formula": "INDIRECT(B4)"}]])), "workbook_formula"),
            (self.proposal(self.group("E5", [[{"formula": 15}]])), "proposal_cell"),
            ('{"groups":[{"sheet":"Budget","start":"E5","rows":[[1e999]]}]}', "proposal_cell"),
        ]
        for reply, reason in invalid:
            with self.subTest(reason=reason), self.assertRaises(adoption.WorkbookProgramRejected) as rejected:
                self.apply(reply, verify)
            self.assertEqual(rejected.exception.reason, reason)
            self.assert_original()
        verify.assert_not_called()

    def test_prepared_source_and_workbook_revisions_are_checked(self):
        verify = Mock()
        self.rules.write_text("external policy change")
        with self.assertRaises(adoption.WorkbookProgramRejected) as rejected:
            self.apply(self.reply, verify)
        self.assertEqual(rejected.exception.reason, "workspace_changed")
        self.assert_original()
        self.rules.write_text("Budget revisions")
        self.book.chmod(0o644)
        with self.assertRaises(adoption.WorkbookProgramRejected) as rejected:
            self.apply(self.reply, verify)
        self.assertEqual(rejected.exception.reason, "workspace_changed")
        self.assertEqual(stat.S_IMODE(self.book.stat().st_mode), 0o644)
        verify.assert_not_called()

    def test_workbook_changed_during_calculation_is_never_replaced(self):
        initial_render = adoption._render

        def render(*args):
            proposed = initial_render(*args)
            self.book.write_bytes(b"external revision before publication")
            return proposed

        verify = Mock()
        with patch.object(adoption, "_render", side_effect=render):
            with self.assertRaises(adoption.WorkbookProgramRejected) as rejected:
                self.apply(self.reply, verify)
        self.assertEqual(rejected.exception.reason, "workspace_changed")
        self.assertEqual(self.book.read_bytes(), b"external revision before publication")
        verify.assert_not_called()

    def test_source_change_after_publication_rolls_back_only_the_workbook(self):
        def verify():
            self.rules.write_text("concurrent policy change")
            return {"code": 0}

        with self.assertRaises(adoption.WorkbookProgramRejected) as rejected:
            self.apply(self.reply, verify)
        self.assertEqual(rejected.exception.reason, "workspace_changed")
        self.assert_original()
        self.assertEqual(self.rules.read_text(), "concurrent policy change")

    def test_concurrent_same_byte_replacement_is_never_rolled_back(self):
        replaced = {}

        def verify():
            external = self.book.with_suffix(".tmp")
            replaced["data"] = self.book.read_bytes()
            external.write_bytes(replaced["data"])
            external.chmod(0o640)
            replaced["inode"] = external.stat().st_ino
            external.replace(self.book)
            return {"code": 1}

        with self.assertRaises(adoption.WorkbookProgramRollbackFailed):
            self.apply(self.reply, verify)
        self.assertEqual(self.book.read_bytes(), replaced["data"])
        self.assertEqual(self.book.stat().st_ino, replaced["inode"])
