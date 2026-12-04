import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mygalia.harness import (
    Harness, ReviewFinding, Verification, fit_wide_review, review_quote_matches, review_retraction, shown_review_source,
)
from mygalia.models import Usage
from mygalia.sandbox import CommandResult
from mygalia.workers import WorkerReport
from mygalia.workspace import Workspace


CALL = "return state.copy()"
DEFINITION = "return State(dict(self.stock))"
PROTECTED = "# Public test source stays intact.\n"
FINDING = {"action": "repair", "summary": "The copy may still alias the live stock dictionary.",
           "path": "batch.py", "quote": CALL}
INSPECT = {"action": "inspect", "items": [{"kind": "read", "path": "state.py", "match": "def copy"}]}
SECOND_WINDOW = {"kind": "read", "path": "batch.py", "match": "def replay"}
INSPECT_TWO = {"action": "inspect", "items": [*INSPECT["items"], SECOND_WINDOW]}
RETRACT = {"action": "retract", "summary": "The helper constructs a fresh dictionary.", "path": "batch.py",
           "quote": CALL}
SUPPORT_RETRACT = {**RETRACT, "support_path": "state.py", "quote": DEFINITION}
REVIEW_WINDOW_PADDING = "        # " + "review context " * 44 + "\n"


class ReconsiderationSourceTests(unittest.TestCase):
    def run_case(self, responses, *, calls, concurrent_change=False, concurrent_change_at=3, helper_padding="",
                 revisions=None, **options):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        batch = root / "batch.py"
        batch.write_text("from state import State\n\ndef replay(state: State):\n    return state\n")
        state = root / "state.py"
        original_helper = "class State:\n    def copy(self):\n" + helper_padding + "        " + DEFINITION + "\n"
        state.write_text(original_helper)
        protected = root / "test_keep.py"
        protected.write_text(PROTECTED)

        class Frontier:
            provider = "anthropic"
            model = "claude-haiku-5-5"
            input_bytes = 8000

            def __init__(self):
                self.usage = Usage()
                self.requests = []
                self.actions = iter(responses)

            def call(self, system, prompt, *, phase, format_schema=None, **_kwargs):
                assert len((system + prompt).encode()) <= self.input_bytes
                self.requests.append((phase, system, json.loads(prompt), format_schema))
                self.usage.calls += 1
                if concurrent_change and len(self.requests) == concurrent_change_at:
                    state.write_text("class State:\n    def copy(self):\n        return self\n")
                return json.dumps(next(self.actions))

        class PiRepair:
            version = "fixture"

            def repair(self, _root, _task, _verification, initial, *, calls):
                assert initial.code == 1 and calls >= 1
                self.frontier.usage.calls += 1
                batch.write_text(batch.read_text().replace("return state", CALL))
                if revisions is not None:
                    revisions.append(Workspace(root).snapshot())
                return SimpleNamespace(status="handoff", native_termination={"limit_reason": "oracle_handoff"})

        class Check:
            def run(self, _root, *_args, **_kwargs):
                return CommandResult(int(CALL not in batch.read_text()), "fixture check")

        class MapOnly:
            def run(self, worker, *_args, **_kwargs):
                assert worker == "spider"
                return WorkerReport(worker, 0, {"files": ["batch.py"]}, Usage())

        frontier = Frontier()
        pi = PiRepair()
        pi.frontier = frontier
        report = Harness(Check(), frontier, MapOnly(), max_calls=calls, vorace=True, profile="code",
                         worker_policy="none", pi_repair=pi, **options).run(
            root, "Copy state for batch replay without touching its original data.", Verification(("verify",)),
        )
        self.assertEqual(protected.read_text(), PROTECTED)
        if not concurrent_change:
            self.assertEqual(state.read_text(), original_helper)
            self.assertEqual(report.changes, ["batch.py"])
        self.assertEqual(report.frontier_phases[0]["action"], "handoff")
        self.assertEqual(report.frontier_phases[0]["check_after"], 0)
        self.assertEqual(report.verification["code"], 0)
        if revisions is not None:
            revisions.append(Workspace(root).snapshot())
        return report, frontier.requests

    def assert_support_schema(self, schema):
        self.assertIn("support_path", schema["properties"])
        self.assertIn("support_line", schema["properties"])
        self.assertNotIn("path", schema["properties"])
        self.assertNotIn("inspect", schema["properties"]["action"]["enum"])

    def test_one_exact_read_supplies_the_copied_dictionary_proof(self):
        report, requests = self.run_case([FINDING, INSPECT, RETRACT], calls=4)
        self.assertEqual(report.status, "verified")
        self.assertEqual([request[0] for request in requests], ["review", "reconsider", "reconsider"])
        self.assertNotIn(DEFINITION, json.dumps(requests[:2]))
        packet = requests[-1][2]
        self.assertEqual(packet["finding_to_reconsider"], FINDING["summary"])
        self.assertEqual(packet["finding_quote"], CALL)
        self.assertIn("state.py:\nLines 2-3 of 3.\n2:     def copy(self):\n3:         " + DEFINITION,
                      packet["finding_support"])
        self.assertIn("inspect", requests[1][3]["properties"]["action"]["enum"])
        self.assert_support_schema(requests[2][3])

    def test_exact_delivered_auxiliary_quote_can_retract_the_anchored_finding(self):
        retract = {key: value for key, value in SUPPORT_RETRACT.items() if key != "path"}
        report, requests = self.run_case([FINDING, INSPECT, retract], calls=4)
        self.assertEqual(report.status, "verified")
        self.assertEqual([request[0] for request in requests], ["review", "reconsider", "reconsider"])
        packet = requests[-1][2]
        self.assertEqual(packet["finding_path"], "batch.py")
        self.assertEqual(packet["finding_quote"], CALL)
        self.assertIn(DEFINITION, packet["finding_support"])
        self.assert_support_schema(requests[-1][3])
        self.assertIn("retains finding_path", requests[-1][1])
        self.assertNotIn('"action":"finish"', requests[-1][1])
        self.assertNotIn('"action":"inspect"', requests[-1][1])
        self.assertEqual(report.frontier_phases[-1]["retract_proof"], "support_quote")
        self.assertNotIn("retract_rejected_reason", report.frontier_phases[-1])

    def test_repair_without_a_summary_reports_the_missing_field_and_keeps_review_open(self):
        missing_summary = {key: value for key, value in FINDING.items() if key != "summary"}
        report, requests = self.run_case([missing_summary, FINDING, INSPECT, SUPPORT_RETRACT], calls=5)
        self.assertEqual([request[0] for request in requests], ["review", "review", "reconsider", "reconsider"])
        self.assertEqual(report.frontier_phases[1]["review_rejected_reason"], "missing_finding_summary")
        self.assertIn('non-empty "summary"', requests[1][2]["feedback"])
        self.assertEqual(report.frontier_phases[-1]["retract_proof"], "support_quote")
        self.assertEqual(report.status, "verified")

        blank_summary = {**FINDING, "summary": " \t\n"}
        for responses, calls in (([FINDING, blank_summary], 3), ([FINDING, blank_summary, {"action": "finish"}], 4)):
            with self.subTest(calls=calls):
                report, requests = self.run_case(responses, calls=calls)
                self.assertEqual(report.frontier_phases[2]["review_rejected_reason"], "missing_finding_summary")
                self.assertEqual(requests[-1][0], "reconsider")
                self.assertEqual(requests[-1][2]["finding_to_reconsider"], FINDING["summary"])
                self.assertEqual(requests[-1][2]["finding_quote"], CALL)
                self.assertEqual(report.status, "stopped")
                if calls == 3:
                    self.assertIn('non-empty "summary"', report.summary)
                else:
                    self.assertIn('non-empty "summary"', requests[-1][2]["feedback"])
                    self.assertEqual(report.frontier_phases[-1]["action"], "invalid_response")

    def test_final_repair_qualifies_only_citations_shown_on_the_current_revision(self):
        repair = {**FINDING, "path": "state.py", "quote": DEFINITION}
        inspect_batch = {"action": "inspect", "items": [SECOND_WINDOW]}
        cases = (
            (INSPECT, repair, None),
            (INSPECT, {**repair, "quote": "return fabricated_state"}, "quote_not_current"),
            (INSPECT, {**repair, "quote": ""}, "missing_citation"),
            (inspect_batch, repair, "quote_not_shown"),
            (INSPECT, {**repair, "path": "test_keep.py", "quote": PROTECTED.strip()}, "path_unavailable"),
        )
        for inspection, action, rejection in cases:
            with self.subTest(rejection=rejection):
                report, requests = self.run_case([inspection, action], calls=3, review_reads_first=True)
                self.assertEqual([request[0] for request in requests], ["review", "final_review"])
                self.assertEqual(report.status, "stopped")
                turn = report.frontier_phases[-1]
                self.assertEqual(turn["action"], "repair")
                self.assertEqual(turn.get("review_rejected_reason"), rejection)
                if rejection is None:
                    self.assertIn(DEFINITION, requests[-1][2]["evidence"])
                    self.assertEqual(turn["review_finding_proof"], "current_quote")
                else:
                    self.assertNotIn("review_finding_proof", turn)
                    self.assertNotIn(action["summary"], report.summary)

        report, requests = self.run_case([INSPECT, repair], calls=3, review_reads_first=True, concurrent_change=True,
                                         concurrent_change_at=2)
        self.assertIn(DEFINITION, requests[-1][2]["evidence"])
        self.assertIn("stale_verification", report.events)
        self.assertEqual(report.frontier_phases[-1]["review_rejected_reason"], "stale_revision")
        self.assertNotIn("review_finding_proof", report.frontier_phases[-1])
        self.assertNotEqual(report.status, "verified")

        def mutate_after_quote(workspace, action):
            matched = review_quote_matches(workspace, action)
            workspace.path("state.py").write_text("class State:\n    def copy(self):\n        return self\n")
            return matched

        with patch("mygalia.harness.review_quote_matches", side_effect=mutate_after_quote):
            report, _ = self.run_case([INSPECT, repair], calls=3, review_reads_first=True, concurrent_change=True,
                                      concurrent_change_at=0)
        self.assertIn("stale_verification", report.events)
        self.assertEqual(report.frontier_phases[-1]["review_rejected_reason"], "stale_revision")
        self.assertNotIn("review_finding_proof", report.frontier_phases[-1])
        self.assertEqual(report.status, "stopped")

    def test_final_repair_does_not_reuse_the_prior_quote_for_a_new_finding(self):
        for summary, proof in ((FINDING["summary"], "current_quote"), ("There is also a replay ordering defect.", None)):
            with self.subTest(proof=proof):
                report, requests = self.run_case([FINDING, INSPECT, {"action": "repair", "summary": summary}], calls=4)
                self.assert_support_schema(requests[-1][3])
                self.assertEqual(requests[-1][2]["finding_to_reconsider"], FINDING["summary"])
                self.assertEqual(report.status, "stopped")
                self.assertEqual(report.frontier_phases[-1].get("review_finding_proof"), proof)
                if proof is None:
                    self.assertEqual(report.frontier_phases[-1]["review_rejected_reason"], "missing_citation")

    def test_third_review_call_can_resolve_a_finding_without_changing_the_verified_revision(self):
        revisions = []
        for remaining in (2, 3):
            with self.subTest(post_pi_calls=remaining):
                report, requests = self.run_case([INSPECT, FINDING, RETRACT], calls=remaining + 1,
                                                 review_reads_first=True, revisions=revisions)
                pi, inspection, finding, *reconsideration = report.frontier_phases
                self.assertEqual((pi["calls"], pi["check_after"], report.verification["code"]), (1, 0, 0))
                self.assertEqual(inspection["inspection_batch"]["processed"], 1)
                self.assertIn(DEFINITION, requests[1][2]["evidence"])
                self.assertEqual(finding["action"], "repair")
                self.assertEqual(report.frontier["calls"], remaining + 1)
                if remaining == 2:
                    self.assertEqual([request[0] for request in requests], ["review", "final_review"])
                    self.assertEqual(finding["review_finding_proof"], "current_quote")
                    self.assertEqual(report.status, "stopped")
                else:
                    self.assertEqual([request[0] for request in requests], ["review", "review", "reconsider"])
                    self.assertEqual(requests[2][2]["finding_to_reconsider"], FINDING["summary"])
                    self.assertEqual(reconsideration[0]["retract_proof"], "current_quote")
                    self.assertEqual(report.status, "verified")
        self.assertEqual(len(revisions), 4)
        self.assertTrue(all(revision == revisions[0] for revision in revisions[1:]))

    def test_exact_review_window_keeps_complete_lines_without_repeating_contained_excerpt(self):
        broader = {"action": "inspect", "items": [{"kind": "read", "path": "state.py", "match": "class State"}]}
        report, requests = self.run_case([INSPECT, broader, {"action": "finish"}], calls=4,
                                         review_reads_first=True)
        first_read, final_read = (request[2]["evidence"] for request in requests[1:])
        self.assertIn("Lines 2-3 of 3", first_read)
        self.assertIn("Lines 1-3 of 3", final_read)
        self.assertEqual(final_read.count(DEFINITION), 1)
        self.assertEqual(report.frontier_phases[-1]["review_read_receipt"], {"delivered": 1, "held": 0})
        self.assertEqual(report.status, "verified")

    def test_review_reads_first_delivers_and_reuses_the_exact_window(self):
        finish = {"action": "finish", "summary": "The copy constructs an independent dictionary."}
        with patch.object(Workspace, "read", autospec=True, side_effect=Workspace.read) as read:
            report, requests = self.run_case([INSPECT, INSPECT, finish], calls=4, review_reads_first=True,
                                             helper_padding=REVIEW_WINDOW_PADDING)
        self.assertEqual([request[0] for request in requests], ["review", "review", "final_review"])
        self.assertNotIn(DEFINITION, json.dumps(requests[0][2]))
        for request in requests[1:]:
            self.assertIn("4:         " + DEFINITION, request[2]["evidence"])
        self.assertEqual([turn["inspection_batch"]["processed"] for turn in report.frontier_phases
                          if "inspection_batch" in turn], [1, 0])
        duplicate, final_turn = report.frontier_phases[-2:]
        self.assertEqual(duplicate["inspection_batch"]["duplicates"], 1)
        for turn in (duplicate, final_turn):
            self.assertEqual(turn["review_read_receipt"], {"delivered": 1, "held": 0})
        state_reads = [call for call in read.call_args_list if call.args[1] == "state.py"]
        self.assertEqual(len(state_reads), 1)
        self.assertEqual(final_turn["action"], "finish")
        self.assertEqual(report.status, "verified")

    def test_review_reads_first_discards_a_window_when_the_reviewed_revision_changes(self):
        finish = {"action": "finish", "summary": "The inspected copy is independent."}
        stop = {"action": "stop", "summary": "The previous read belongs to a different revision."}
        report, requests = self.run_case([INSPECT, finish, stop], calls=4, review_reads_first=True,
                                         concurrent_change=True, concurrent_change_at=2,
                                         helper_padding=REVIEW_WINDOW_PADDING)
        self.assertEqual([request[0] for request in requests], ["review", "review", "final_review"])
        self.assertIn("4:         " + DEFINITION, requests[1][2]["evidence"])
        self.assertNotIn("4:         " + DEFINITION, json.dumps(requests[2][2]))
        self.assertEqual(report.frontier_phases[2]["review_read_receipt"]["delivered"], 1)
        self.assertEqual(report.frontier_phases[3].get("review_read_receipt", {}).get("delivered", 0), 0)
        self.assertIn("stale_verification", report.events)
        self.assertEqual(report.status, "stopped")

    def test_review_reads_first_keeps_a_finding_when_an_inspection_cannot_return_evidence(self):
        missing = {"action": "inspect", "items": [{"kind": "read", "path": "state.py", "match": "def absent"}]}
        for verdict, expected in ((SUPPORT_RETRACT, "verified"), ({"action": "finish"}, "stopped")):
            with self.subTest(expected=expected):
                report, requests = self.run_case([missing, FINDING, INSPECT, verdict], calls=5, review_reads_first=True)
                self.assertEqual([request[0] for request in requests], ["review", "review", "reconsider", "reconsider"])
                self.assertNotIn(DEFINITION, json.dumps(requests[1][2]))
                unavailable = report.frontier_phases[1]["inspection_batch"]
                self.assertEqual(unavailable["processed"], 0)
                self.assertTrue(unavailable["rejected"])
                self.assertTrue(requests[1][2]["feedback"])
                self.assertEqual(requests[-1][2]["finding_to_reconsider"], FINDING["summary"])
                self.assertEqual(requests[-1][2]["finding_quote"], CALL)
                self.assertIn(DEFINITION, requests[-1][2]["finding_support"])
                self.assertEqual(report.status, expected)
                if expected == "verified":
                    self.assertEqual(report.frontier_phases[-1]["retract_proof"], "support_quote")
                else:
                    self.assertEqual(report.frontier_phases[-1]["action"], "invalid_response")

    def test_exact_review_reports_closed_read_refusals_and_safe_feedback(self):
        invalid_anchor = "request-specific-anchor-that-does-not-exist"
        invalid_path = "request-specific-path-that-does-not-exist.py"
        long_text = "request-specific-private-long-line-" * 45
        stop = {"action": "stop", "summary": "The reviewer could not confirm the additional evidence."}
        for item, reason, guidance, padding in (
            ({"path": "state.py", "start": 2, "match": invalid_anchor}, "selector_shape", "either an integer start", ""),
            ({"path": invalid_path, "start": 1}, "path_unavailable", "project-relative path", ""),
            ({"path": "test_keep.py", "start": 1}, "path_unavailable", "Protected and unavailable", ""),
            ({"path": "state.py", "match": invalid_anchor}, "anchor_missing", "a literal present", ""),
            ({"path": "state.py", "start": 99}, "anchor_missing", "a line within the file", ""),
            ({"path": "state.py", "start": 3}, "nonexact", "complete source lines", "        # " + long_text + "\n"),
        ):
            with self.subTest(reason=reason, item=item):
                inspect = {"action": "inspect", "items": [{"kind": "read", **item}]}
                report, requests = self.run_case([inspect, stop], calls=3, review_reads_first=True, helper_padding=padding)
                refusal = report.frontier_phases[1]
                self.assertEqual(refusal["review_inspection_rejections"], {reason: 1})
                self.assertEqual(refusal["inspection_batch"], {"requested": 1, "processed": 0, "deferred": 0,
                                                               "rejected": True})
                self.assertIn(guidance, requests[-1][2]["feedback"])
                for private in (invalid_anchor, invalid_path, PROTECTED.strip(), long_text[:60]):
                    self.assertNotIn(private, json.dumps([refusal, requests[-1][2]]))
                self.assertEqual(report.status, "stopped")

        mixed = {"action": "inspect", "items": [*INSPECT["items"], {"kind": "read", "path": invalid_path, "start": 1}]}
        report, requests = self.run_case([mixed, {"action": "finish"}], calls=3, review_reads_first=True)
        first, final = report.frontier_phases[1:]
        self.assertEqual(first["review_inspection_rejections"], {"path_unavailable": 1})
        self.assertEqual(first["inspection_batch"]["processed"], 1)
        self.assertEqual(final["review_read_receipt"], {"delivered": 1, "held": 0})
        self.assertIn(DEFINITION, requests[-1][2]["evidence"])
        self.assertEqual(report.status, "verified")

    def test_exact_review_rejects_stale_inspection_before_or_during_read(self):
        stop = {"action": "stop", "summary": "The updated revision still requires review."}
        original_read = Workspace.read
        for change_during_read in (False, True):
            with self.subTest(change_during_read=change_during_read):
                def read(workspace, path, *args, **kwargs):
                    result = original_read(workspace, path, *args, **kwargs)
                    if change_during_read and path == "state.py":
                        workspace.path(path).write_text("class State:\n    def copy(self):\n        return self\n")
                    return result

                with patch.object(Workspace, "read", autospec=True, side_effect=read) as reads:
                    report, requests = self.run_case([INSPECT, stop], calls=3, review_reads_first=True,
                                                     concurrent_change=True,
                                                     concurrent_change_at=99 if change_during_read else 1)
                refusal = report.frontier_phases[1]
                self.assertEqual(refusal["review_inspection_rejections"], {"stale_revision": 1})
                self.assertEqual(refusal["inspection_batch"]["processed"], 0)
                self.assertTrue(refusal["inspection_batch"]["rejected"])
                self.assertNotIn("review_read_receipt", report.frontier_phases[-1])
                self.assertNotIn("3:         " + DEFINITION, requests[-1][2].get("evidence", ""))
                self.assertIn("Read the updated dossier", requests[-1][2]["feedback"])
                self.assertIn("stale_verification", report.events)
                self.assertEqual(reads.call_count, int(change_during_read))
                self.assertEqual(report.status, "stopped")

    def test_compact_change_citations_use_only_current_lines_from_the_named_hunk(self):
        path, other = "batch.py", "other.py"
        old_line = '    marker = "removed value"'
        changed_line = '    marker = "current value"'
        another_line = "    sentinel = 0"
        with TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory))
            workspace.path(path).write_text("\n".join(("def replay():", changed_line, "    ready = True",
                                                       another_line, "", "def legacy():", old_line, "")))
            workspace.path(other).write_text("READY = True\n")
            finding = ReviewFinding("The new marker may still contain the old value.", path, changed_line.strip())
            packet = {
                "finding_to_reconsider": finding.summary,
                "finding_path": finding.path,
                "finding_quote": finding.quote,
                "changed_hunks": {path: [[2, 2, [old_line], [changed_line]], [4, 4, ["    sentinel = -1"], [another_line]]]},
                "patch": "--- other.py\n+++ other.py\n@@ -1 +1 @@\n-READY = False\n+READY = True",
            }
            changed = [path, other]
            self.assertEqual(list(shown_review_source(packet, path, (), changed, workspace.root)),
                             [changed_line, another_line])
            self.assertEqual(list(shown_review_source(packet, other, (), changed, workspace.root)), ["READY = True"])
            action = {"action": "retract", "summary": "The new marker contains the current value.", "path": path}
            prompt = json.dumps(packet)
            self.assertEqual(review_retraction(workspace, {**action, "quote": changed_line}, finding, prompt,
                                               changed, ()), (True, "current_quote"))
            self.assertIn(old_line, workspace.path(path).read_text())
            self.assertEqual(review_retraction(workspace, {**action, "quote": old_line}, finding, prompt,
                                               changed, ()), (False, "quote_not_shown"))
            packet["evidence"] = ("other.py: " + workspace.read(other, 1)
                                  + "\n\n" + path + ": " + workspace.read(path, 7))
            self.assertIn(old_line, list(shown_review_source(packet, path, (), changed, workspace.root)))

    def test_compact_change_fitter_preserves_a_held_read_and_requires_current_digests(self):
        paths = [f"module_{name}_" + "revision_context_" * 6 + ".py" for name in ("first", "second", "third")]
        original = [f"item_{index} = {index}" for index in range(120)]
        positions = (2, 10, 20, 45, 65, 88)
        revised = [f"item_{index} = -{index}" if index in positions else line
                   for index, line in enumerate(original)]
        expected = [[index + 1, index + 1, [original[index]], [revised[index]]] for index in positions]
        with TemporaryDirectory() as directory:
            workspace = Workspace(Path(directory))
            for path in paths:
                workspace.path(path).write_text("\n".join(original) + "\n")
            workspace.path("helper.py").write_text('# exact context\nhelper_value = "' + "context " * 80 + '"\n')
            before = workspace.snapshot()
            for path in paths:
                workspace.path(path).write_text("\n".join(revised) + "\n")
            checked = workspace.snapshot()
            window = "helper.py: " + workspace.read("helper.py", 1, byte_limit=1200)
            data = {"task": "Review the synthetic edits.", "patch": "", "small_files": "", "calls_left": 2}
            budget = 2200

            def fit(digests):
                prompt, _ = fit_wide_review(workspace, dict.fromkeys(paths, original), before, paths, data,
                                            {"patch": 1600, "small_files": 1600}, budget,
                                            review_reads=(window,), compact_change_digests=digests)
                self.assertLessEqual(len(prompt.encode()), budget)
                packet = json.loads(prompt)
                self.assertEqual(packet["uncovered_files"], 0)
                return packet

            control = fit(None)
            self.assertNotIn("changed_hunks", control)
            self.assertNotIn(window, control.get("evidence", ""))
            candidate = fit(checked)
            self.assertEqual(candidate["evidence"], window)
            self.assertEqual(candidate["changed_hunks"], dict.fromkeys(paths, expected))
            self.assertEqual(candidate["patch"], "")

            mixed = fit({**checked, paths[0]: before[paths[0]]})
            self.assertEqual(mixed["evidence"], window)
            self.assertEqual(mixed["changed_hunks"], dict.fromkeys(paths[1:], expected))
            self.assertIn("+++ " + paths[0], mixed["patch"])

    def test_compact_change_mode_keeps_a_pending_finding_and_rejects_stale_retraction(self):
        finish = {"action": "finish", "summary": "The initial check passed."}
        stop = {"action": "stop", "summary": "The new revision still needs to address the finding."}
        report, requests = self.run_case([FINDING, finish], calls=3, review_compact_changes=True)
        self.assertEqual(requests[1][0], "reconsider")
        self.assertEqual(requests[1][2]["finding_to_reconsider"], FINDING["summary"])
        self.assertEqual(report.frontier_phases[-1]["action"], "invalid_response")
        self.assertEqual(report.status, "stopped")

        report, requests = self.run_case([FINDING, RETRACT, stop], calls=4, review_compact_changes=True,
                                         concurrent_change=True, concurrent_change_at=2)
        self.assertEqual([request[0] for request in requests], ["review", "reconsider", "final_review"])
        self.assertEqual(requests[-1][2]["prior_defect_to_check"], FINDING["summary"])
        self.assertEqual(report.frontier_phases[-2]["retract_rejected_reason"], "stale_revision")
        self.assertNotIn("retract_proof", report.frontier_phases[-2])
        self.assertEqual(report.status, "stopped")

    def test_numbered_citation_must_name_a_unique_live_line_in_the_delivered_windows(self):
        reference = {"action": "retract", "summary": RETRACT["summary"], "support_line": 3}
        for inspection, action, expected in (
            (INSPECT, reference, "support_line"),
            (INSPECT_TWO, reference, "support_line_not_shown"),
            (INSPECT_TWO, {**reference, "support_path": "state.py"}, "support_line"),
            (INSPECT, {**reference, "support_line": 1}, "support_line_not_shown"),
            (INSPECT, {**reference, "quote": DEFINITION}, "support_reference_conflict"),
        ):
            with self.subTest(inspection=inspection, action=action):
                report, _ = self.run_case([FINDING, inspection, action], calls=4)
                accepted = expected == "support_line"
                self.assertEqual(report.status, "verified" if accepted else "stopped")
                key = "retract_proof" if accepted else "retract_rejected_reason"
                self.assertEqual(report.frontier_phases[-1][key], expected)

    def test_auxiliary_quote_requires_the_finding_path_and_an_exact_delivered_window(self):
        cases = (
            ("no_window", [FINDING, SUPPORT_RETRACT], 3, "support_unavailable"),
            ("wrong_finding", [FINDING, INSPECT, {**SUPPORT_RETRACT, "path": "state.py"}], 4, "finding_path"),
            ("unseen_live_text", [FINDING, INSPECT, {**SUPPORT_RETRACT, "quote": "class State:"}], 4,
             "support_not_shown"),
            ("invented_text", [FINDING, INSPECT, {**SUPPORT_RETRACT, "quote": "return State(self.stock)"}], 4,
             "quote_not_current"),
            ("protected", [FINDING, INSPECT, {
                **SUPPORT_RETRACT, "support_path": "test_keep.py", "quote": PROTECTED.strip(),
            }], 4, "support_unavailable"),
        )
        for scenario, responses, calls, reason in cases:
            with self.subTest(scenario=scenario):
                report, requests = self.run_case(responses, calls=calls)
                self.assertEqual(report.status, "stopped")
                self.assertEqual(report.frontier_phases[-1]["action"], "retract")
                self.assertEqual(report.frontier_phases[-1]["retract_rejected_reason"], reason)
                self.assertNotIn("retract_proof", report.frontier_phases[-1])
                self.assertNotIn(PROTECTED, json.dumps(requests))
                if scenario == "unseen_live_text":
                    self.assertNotIn("class State:", requests[-1][2]["finding_support"])

    def test_last_turn_and_second_inspection_are_refused(self):
        for responses, calls, expected in (([FINDING, INSPECT_TWO], 3, 0), ([FINDING, INSPECT_TWO, INSPECT], 5, 2)):
            with self.subTest(calls=calls):
                report, requests = self.run_case(responses, calls=calls)
                self.assertEqual(report.status, "stopped")
                batches = [turn["inspection_batch"] for turn in report.frontier_phases if "inspection_batch" in turn]
                self.assertEqual(sum(batch["processed"] for batch in batches), expected)
                self.assertTrue(batches[-1]["rejected"])
                if expected:
                    self.assert_support_schema(requests[-1][3])
                else:
                    self.assertIsNone(requests[-1][3])

    def test_two_exact_windows_are_sent_in_one_batch_before_an_explicit_verdict(self):
        report, requests = self.run_case([FINDING, INSPECT_TWO, RETRACT], calls=4)
        self.assertEqual(report.status, "verified")
        self.assertEqual([request[0] for request in requests], ["review", "reconsider", "reconsider"])
        self.assertEqual(report.frontier_phases[-2]["inspection_batch"]["processed"], 2)
        self.assertEqual(requests[-1][2]["finding_to_reconsider"], FINDING["summary"])
        self.assertEqual(requests[-1][2]["finding_quote"], CALL)
        helper, caller = requests[-1][2]["finding_support"].split("\n\n")
        self.assertIn("state.py:\nLines 2-3 of 3.", helper)
        self.assertIn(DEFINITION, helper)
        self.assertIn("batch.py:\nLines 3-4 of 4.", caller)
        self.assertIn(CALL, caller)
        self.assertEqual(requests[1][3]["properties"]["items"]["items"]["properties"]["kind"]["const"], "read")
        self.assert_support_schema(requests[-1][3])

    def test_a_missing_anchor_or_a_third_window_rejects_the_entire_batch(self):
        missing = {**SECOND_WINDOW, "match": "def missing"}
        for items in ([*INSPECT["items"], missing], [*INSPECT_TWO["items"], missing]):
            with self.subTest(items=items):
                inspect = {"action": "inspect", "items": items}
                report, requests = self.run_case([FINDING, inspect], calls=4)
                self.assertEqual(report.status, "stopped")
                self.assertEqual(len(requests), 2)
                batch = report.frontier_phases[-1]["inspection_batch"]
                self.assertTrue(batch["rejected"])
                self.assertEqual(batch["processed"], 0)

    def test_changed_revision_cannot_retract_using_the_supporting_source(self):
        report, requests = self.run_case([FINDING, INSPECT_TWO, SUPPORT_RETRACT], calls=4, concurrent_change=True)
        self.assertIn(DEFINITION, requests[-1][2]["finding_support"])
        self.assertNotEqual(report.status, "verified")
        self.assertIn("stale_verification", report.events)
        self.assertEqual(report.frontier_phases[-1]["retract_rejected_reason"], "stale_revision")
        self.assertNotIn("retract_proof", report.frontier_phases[-1])

    def test_support_cannot_replace_the_finding_path_or_read_protected_tests(self):
        elsewhere = {**RETRACT, "path": "state.py", "quote": DEFINITION}
        report, requests = self.run_case([FINDING, INSPECT, elsewhere], calls=4)
        self.assertIn(DEFINITION, requests[-1][2]["finding_support"])
        self.assertEqual(report.status, "stopped")

        protected = {"action": "inspect", "items": [{"kind": "read", "path": "test_keep.py", "start": 1}]}
        report, requests = self.run_case([FINDING, protected], calls=4)
        self.assertEqual(report.status, "stopped")
        self.assertTrue(report.frontier_phases[-1]["inspection_batch"]["rejected"])
        self.assertNotIn(PROTECTED, json.dumps(requests))
