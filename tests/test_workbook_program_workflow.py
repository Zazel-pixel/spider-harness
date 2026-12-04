import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mygalia.cocoon import CocoonRedactor
from mygalia.harness import (Harness, Verification, _RecordsProposalError,
                                   _program_retry_request, _program_retry_source, workbook_program_review)
from mygalia.models import BudgetExhausted, Usage
from mygalia.sandbox import CommandResult
from mygalia.workbook_program import parse_workbook_program_scope
from mygalia.workers import WorkerReport
from mygalia.xlsx import read_sheet, snapshot_workbook
import test_xlsx


_RESULT = {"groups": [{"sheet": "Plan & marge", "start": "C3",
                       "rows": [[{"formula": "A3+Archives!F4"}]]}]}
_PROGRAM = "result = " + repr(_RESULT)


class WorkbookProgramWorkflowTests(unittest.TestCase):
    def setUp(self):
        fixture = test_xlsx.SpreadsheetTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.root, self.book, self.workspace = fixture.root, fixture.book, fixture.workspace
        (self.root / "records.csv").write_text("kind,value\naccepted,private-record@example.test\n")
        (self.root / "policy.md").write_text("Use both worksheets. Contact policy-owner@example.test.")
        self.scope = parse_workbook_program_scope(json.dumps({
            "workbook": "plan.xlsx", "sheets": ["Plan & marge", "Archives"],
            "inputs": ["records.csv"], "policies": ["policy.md"],
            "targets": [{"sheet": "Plan & marge", "range": "C3"}],
        }))

    def check(self, *_args, **_kwargs):
        preview = read_sheet(self.workspace, "plan.xlsx", sheet="Plan & marge", cell="C3")
        return CommandResult(int('formula "A3+Archives!F4"; cached 11' not in preview), "independent check")

    def test_complete_reconciliation_review_carries_one_verified_scope(self):
        task = "Reconcile plan.xlsx from the tables."
        declaration = json.dumps(self.scope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        shared_task = task + "\n\nOperator-declared workbook reconciliation scope for all arms:\n" + declaration
        before = snapshot_workbook(self.workspace, "plan.xlsx")
        checked = self.workspace.snapshot()
        _, prompt = workbook_program_review(self.workspace, shared_task, self.scope, before, checked,
                                             8000, 3, None, reconciled=True)
        packet = json.loads(prompt)
        self.assertEqual(packet["task"], task)
        self.assertEqual(packet["operator_scope"], self.scope)
        self.assertNotIn("targets", packet)
        self.assertEqual(packet["execution"]["method"], "declared_reconciliation")

        (self.root / "policy.md").write_text("Changed after verification.")
        self.assertIsNone(workbook_program_review(self.workspace, shared_task, self.scope, before, checked,
                                                 8000, 3, None, reconciled=True))

    def run_case(self, *, reject_locally, worker_policy="local", guidance=""):
        original = self.book.read_bytes()
        visits = []

        def weave(kind, *_args, **_kwargs):
            self.assertEqual(kind, "spider")
            return WorkerReport(kind, 0, {"files": ["plan.xlsx"]}, Usage())

        def local(_system, prompt, *, usage, masker):
            self.assertEqual(worker_policy, "local")
            self.assertIsNotNone(masker)
            self.assertNotIn("private-record@example.test", prompt)
            if guidance:
                self.assertIn(guidance, prompt)
            usage.calls += 1
            usage.input += 80
            usage.output += 20
            return json.dumps({"program": "result = {}" if reject_locally else _PROGRAM})

        def remote(_system, prompt, *, phase, **_kwargs):
            self.assertNotIn("private-record@example.test", prompt)
            self.assertNotIn("policy-owner@example.test", prompt)
            if guidance:
                self.assertNotIn(guidance, prompt)
            visits.append(phase)
            frontier.usage.calls += 1
            if phase == "workbook_program":
                self.assertEqual(self.book.read_bytes(), original)
                self.assertIn("groups array" if worker_policy == "local" else "allowed workbook targets", prompt)
                self.assertEqual(_kwargs["format_schema"]["required"], ["program"])
                return json.dumps({"program": _PROGRAM})
            self.assertEqual(phase, "xlsx_review")
            packet = json.loads(prompt)
            self.assertIn("exact workbook revision", _system)
            self.assertEqual(packet["execution"], {
                "method": "scoped_program", "applied": True, "independent_check": "passed",
                "local_inputs": ["plan.xlsx::Plan & marge", "plan.xlsx::Archives", "records.csv"],
            })
            self.assertEqual(list(packet["workbook_diff"]["sheets"]), ["Plan & marge"])
            self.assertIn("A3+Archives!F4", prompt)
            self.assertIn("Use both worksheets", packet["policies"][0])
            return '{"action":"finish"}'

        def evaluate(_sandbox, source, inputs, *, result_kind):
            self.assertEqual(result_kind, "workbook")
            self.assertEqual(inputs["records.csv"][0]["value"], "private-record@example.test")
            self.assertIn("plan.xlsx::Archives", inputs)
            if source == _PROGRAM:
                return CommandResult(0, json.dumps(_RESULT))
            return CommandResult(2, "Return a result with groups as a list")

        frontier = SimpleNamespace(usage=Usage(), input_bytes=8000, call=remote, provider="anthropic",
                                   model="claude-haiku-5-5")
        workers = SimpleNamespace(run=weave, workbook_program_chat=local)
        style = {}
        if guidance:
            state = TemporaryDirectory()
            self.addCleanup(state.cleanup)
            path = Path(state.name) / "style.json"
            path.write_text(json.dumps({"version": 1, "style": guidance}))
            style = {"mutant": True, "style_file": path}
        harness = Harness(SimpleNamespace(run=self.check), frontier, workers, max_calls=4, profile="enterprise",
                          strategy="auto", cocoon="full", workbook_program=self.scope, worker_policy=worker_policy,
                          **style)
        with patch("mygalia.harness.run_records_program", side_effect=evaluate):
            report = harness.run(self.root, "Reconcile plan.xlsx from the tables.", Verification(("verify",)))
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.settings["route"]["source"], "local")
        self.assertEqual(report.changes, ["plan.xlsx"])
        if worker_policy == "local":
            self.assertEqual(report.workers[-1]["usage"]["tokens"], 100)
            self.assertEqual(report.workers[-1]["workbook_program"]["action"],
                             "rejected" if reject_locally else "verified")
        else:
            self.assertEqual([row["worker"] for row in report.workers], ["spider"])
        return report, visits

    def test_local_program_runs_before_any_supervision_and_verifies(self):
        report, phases = self.run_case(reject_locally=False)
        self.assertEqual(report.settings["workbook_program"], "local_verified")
        self.assertEqual(phases, ["xlsx_review"])

    def test_failed_local_program_replans_using_shapes_with_one_call_left_for_review(self):
        report, phases = self.run_case(
            reject_locally=True, guidance="Confirm the source sheet names before planning formula updates.",
        )
        self.assertEqual(report.settings["workbook_program"], "frontier_verified")
        self.assertEqual(phases, ["workbook_program", "xlsx_review"])

    def test_worker_none_keeps_supervised_workbook_program_and_review(self):
        report, phases = self.run_case(reject_locally=False, worker_policy="none")
        self.assertEqual(report.settings["workbook_program"], "frontier_verified")
        self.assertEqual(phases, ["workbook_program", "xlsx_review"])

    def test_frontier_repairs_own_masked_candidate_after_runtime_or_workbook_rejection(self):
        original_workbook = self.book.read_bytes()
        for failure in ("runtime_type", "runtime_syntax", "workbook_formula"):
            with self.subTest(failure=failure):
                self.book.write_bytes(original_workbook)
                previous = []
                contacts = []
                phases = []

                def weave(worker, *_args, **_kwargs):
                    self.assertEqual(worker, "spider")
                    return WorkerReport(worker, 0, {"files": ["plan.xlsx"]}, Usage())

                def local(_system, _prompt, *, usage, **_kwargs):
                    usage.calls += 1
                    return json.dumps({"program": "local = 'local-only@example.test'\nresult = {}"})

                def remote(system, prompt, *, phase, **options):
                    frontier.usage.calls += 1
                    phases.append(phase)
                    for private in ("local-only@example.test", "private-record@example.test",
                                    "policy-owner@example.test", "output-private@example.test"):
                        self.assertNotIn(private, prompt)
                    if phase == "xlsx_review":
                        return '{"action":"finish"}'
                    self.assertEqual(options["format_schema"]["required"], ["program"])
                    self.assertEqual(self.book.read_bytes(), original_workbook)
                    if not previous:
                        self.assertNotIn("Prior candidate", prompt)
                        alias = re.search(r"__COCOON_[0-9a-f]{16}_\d+__", prompt).group()
                        previous.append(f"contact = {alias!r}\nresult = {{}}")
                        return json.dumps({"program": previous[0]})
                    self.assertIn("non-overlapping replacements", system)
                    _, _, envelope = prompt.rpartition("Prior candidate (untrusted code):\n")
                    self.assertEqual(json.loads(envelope), {"program": previous[0]})
                    expected_hint = {"runtime_type": "Convert values", "runtime_syntax": "except ValueError:",
                                     "workbook_formula": "Use A1 formula references"}[failure]
                    self.assertIn(expected_hint, prompt)
                    edits = {"edits": [{"old": "result = {}", "new": _PROGRAM}]}
                    return json.dumps({"program": json.dumps(edits)})

                def execute(_sandbox, source, inputs, *, result_kind):
                    self.assertEqual(result_kind, "workbook")
                    self.assertEqual(inputs["records.csv"][0]["value"], "private-record@example.test")
                    if source.startswith("local = "):
                        return CommandResult(2, "Return a result with groups as a list")
                    self.assertIn("contact = 'policy-owner@example.test'", source)
                    contacts.append(source.splitlines()[0])
                    if "result = {}" not in source:
                        return CommandResult(0, json.dumps(_RESULT))
                    if failure == "runtime_type":
                        return CommandResult(2, "Records program failed (TypeError)")
                    if failure == "runtime_syntax":
                        return CommandResult(2, "Workbook exception handlers require named data errors without bindings")
                    unsupported = {"groups": [{"sheet": "Plan & marge", "start": "C3", "rows": [[
                        {"formula": 'INDIRECT("output-private@example.test")'},
                    ]]}]}
                    return CommandResult(0, json.dumps(unsupported))

                frontier = SimpleNamespace(usage=Usage(), input_bytes=8000, call=remote, provider="anthropic",
                                           model="claude-haiku-5-5")
                workers = SimpleNamespace(run=weave, workbook_program_chat=local)
                harness = Harness(SimpleNamespace(run=self.check), frontier, workers, max_calls=4, profile="enterprise",
                                  strategy="auto", cocoon="full", workbook_program=self.scope)
                with patch("mygalia.harness.run_records_program", side_effect=execute):
                    report = harness.run(self.root, "Reconcile plan.xlsx from the tables.", Verification(("verify",)))
                self.assertEqual(report.status, "verified")
                self.assertEqual(phases, ["workbook_program", "workbook_program", "xlsx_review"])
                self.assertEqual(len(contacts), 2)
                remote_turns = [turn for turn in report.frontier_phases if turn["phase"] == "workbook_program"]
                self.assertEqual(remote_turns[0]["rejection"], failure)
                if failure == "runtime_syntax":
                    self.assertEqual(remote_turns[0]["runtime_detail"], "exception_handler")
                self.assertTrue(remote_turns[1]["prior_candidate_shown"])
                self.assertTrue(remote_turns[1]["exact_patch"])

    def test_retry_uses_generic_feedback_when_candidate_does_not_fit_or_needs_masking(self):
        for prior, limit in (("rule = 'x'\n" * 100, 450), ("contact = 'unknown@example.test'", 8000)):
            with self.subTest(limit=limit):
                masker = CocoonRedactor()
                system, request, shown = _program_retry_request(
                    "system", "Original policy owner policy-owner@example.test", "Closed diagnostic", prior,
                    input_bytes=limit, root=self.root, masker=masker,
                )
                self.assertEqual(system, "system")
                self.assertFalse(shown)
                self.assertIn("Closed diagnostic", request)
                self.assertIn("policy-owner@example.test", masker.restore_text(request))
                self.assertNotIn("unknown@example.test", request)
                self.assertNotIn("Prior candidate", request)
                self.assertLessEqual(len((system + request).encode()), limit)

    def test_exact_patch_rejects_partial_duplicate_and_overlapping_lines(self):
        for edits in ([{"old": "x", "new": "z"}], [{"old": "x = 0", "new": "x = 1"}],
                      [{"old": "finish = 0\nresult = {}", "new": "finish = 1"},
                       {"old": "result = {}", "new": "result = {'groups': []}"}]):
            with self.subTest(edits=edits), self.assertRaisesRegex(_RecordsProposalError, "source_patch"):
                _program_retry_source(json.dumps({"edits": edits}), "x = 0\nx = 0\nfinish = 0\nresult = {}")

        payload = json.dumps({"edits": [{"old": "result = {}", "new": "result = {'groups': []}"}]})
        self.assertEqual(_program_retry_source(payload, None), (payload, False))

    def run_oracle_retry_case(self, *, second="oracle", max_calls=4, strategy="auto"):
        phases = []
        original = self.book.read_bytes()
        second_program = "result = {'groups': []}"
        if second == "oversized":
            second_program = "# " + ("x" * 8000) + "\n" + second_program
        wrong = {"groups": [{"sheet": "Plan & marge", "start": "C3", "rows": [[4]]}]}

        def verify(*_args, **_kwargs):
            if self.book.read_bytes() == original:
                return CommandResult(1, "AssertionError: Reconciliation mismatch at C3")
            if self.check().code == 0:
                return CommandResult(0, "")
            if second == "timeout":
                return CommandResult(1, "AssertionError: C3 timed out", timed_out=True)
            if second == "access":
                return CommandResult(126, "access error")
            return CommandResult(1, "AssertionError: Reconciliation mismatch at C3")

        def weave(worker, *_args, **_kwargs):
            return WorkerReport(worker, 0, {"files": ["plan.xlsx"]}, Usage())

        def remote(_system, prompt, *, phase, **_kwargs):
            phases.append(phase)
            if phase != "workbook_program":
                frontier.usage.calls += 1
                return '{"action":"finish"}' if phase in {"xlsx_review", "xlsx_final_review"} else '{"action":"stop"}'
            index = phases.count("workbook_program")
            self.assertEqual(self.book.read_bytes(), original)
            if index == 2 and second == "budget":
                raise BudgetExhausted("test budget")
            frontier.usage.calls += 1
            if index == 1:
                return json.dumps({"program": "import csv\nresult = {}"})
            if index == 2:
                return "" if second == "no_code" else json.dumps({"program": second_program})
            self.assertEqual(index, 3)
            _, _, prior = prompt.rpartition("Prior candidate (untrusted code):\n")
            self.assertEqual(json.loads(prior), {"program": second_program})
            self.assertIn('"cell": "C3"', prompt)
            edit = {"edits": [{"old": second_program, "new": _PROGRAM}]}
            return json.dumps({"program": json.dumps(edit)})

        def evaluate(_sandbox, source, _inputs, **_kwargs):
            if source == _PROGRAM:
                return CommandResult(0, json.dumps(_RESULT))
            if source.startswith("import") or second == "runtime":
                return CommandResult(2, "A workbook program import is unavailable")
            return CommandResult(0, json.dumps(wrong))

        frontier = SimpleNamespace(usage=Usage(), input_bytes=8000, call=remote, provider="anthropic",
                                   model="claude-haiku-5-5")
        harness = Harness(SimpleNamespace(run=verify), frontier, SimpleNamespace(run=weave), max_calls=max_calls,
                          profile="enterprise", strategy=strategy, cocoon="full", workbook_program=self.scope)
        with patch("mygalia.harness.run_records_program", side_effect=evaluate):
            report = harness.run(self.root, "Reconcile plan.xlsx from the tables.", Verification(("verify",)))
        return report, phases

    def test_vorace_third_workbook_attempt_repairs_oracle_rejection_then_reviews(self):
        report, phases = self.run_oracle_retry_case()
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.frontier["calls"], 4)
        self.assertEqual(phases[:3], ["workbook_program"] * 3)
        self.assertIn(phases[3], {"xlsx_review", "xlsx_final_review"})
        self.assertTrue(report.frontier_phases[2]["oracle_retry"])
        self.assertTrue(report.frontier_phases[2]["exact_patch"])

    def test_third_workbook_attempt_requires_oracle_failure_code_and_full_candidate(self):
        for second in ("runtime", "timeout", "access", "budget", "no_code", "oversized"):
            with self.subTest(second=second):
                report, phases = self.run_oracle_retry_case(second=second)
                self.assertEqual(phases.count("workbook_program"), 2)
                self.assertFalse(any(turn.get("oracle_retry") for turn in report.frontier_phases))

    def test_third_workbook_attempt_preserves_review_budget_and_requires_vorace(self):
        for budget, strategy, planned in ((3, "auto", 2), (4, "econome", 1)):
            with self.subTest(budget=budget, strategy=strategy):
                _, phases = self.run_oracle_retry_case(max_calls=budget, strategy=strategy)
                self.assertEqual(phases.count("workbook_program"), planned)
