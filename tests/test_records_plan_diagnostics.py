import json
from pathlib import Path
import signal
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mygalia.harness import (
    Harness, _RecordsProposalError, _program_retry_excerpt, _program_retry_source, original_failure_line, records_program,
)
from mygalia.models import Usage
from mygalia.records_plan import RecordsPlanOutputError, RecordsPlanRollbackFailed
from mygalia.records_runtime import WORKBOOK_PROGRAM_FORMAT
from mygalia.sandbox import CommandResult


_PRIVATE = "private fixture diagnostic"
_VALID = "result = {'rows': [], 'summary': {}}"


class FixtureFrontier:
    output_tokens = 70

    def __init__(self, first, output_count, *, provider=None, model=None):
        self.usage = Usage()
        self.calls = []
        self.options = []
        self.provider, self.model = provider, model
        self.first = first
        self.output_count = output_count

    def call(self, _system, request, **kwargs):
        self.calls.append(request)
        self.options.append(kwargs)
        self.usage.calls += 1
        self.usage.output += self.output_count if len(self.calls) == 1 else 12
        if len(self.calls) == 1:
            return self.first
        return json.dumps({"program": _VALID}) if "format_schema" in kwargs else _VALID


class RecordsPlanDiagnosticsTests(unittest.TestCase):
    def test_preprocessing_only_removes_unused_leading_transport_imports(self):
        source = "import csv, json as codec, decimal as numbers\n" + _VALID
        prepared, original = records_program(source, None, include_original=True, normalize_records_io=True)
        self.assertEqual(prepared, "import decimal as numbers\n" + _VALID)
        self.assertEqual(original, source)
        for unchanged in (
            "import json as codec\nvalue = codec.loads('[]')\n" + _VALID,
            "import json as inputs\n" + _VALID,
            "import private_library\n" + _VALID,
            "x = 0\nimport csv\n" + _VALID,
        ):
            with self.subTest(source=unchanged):
                self.assertEqual(records_program(unchanged, None, normalize_records_io=True), unchanged)

    def test_partial_retry_prefers_the_failing_statement_without_exposing_other_lines(self):
        body = "def derive(row):\n    amount = row['net'] + 10\n    return amount\n"
        prior = body + "\n".join(f"note_{index} = {'context' * 8!r}" for index in range(10))
        usual, _ = _program_retry_excerpt(prior, 125)
        targeted, spans = _program_retry_excerpt(prior, 125, focus_line=2)
        self.assertNotIn("def derive", usual)
        self.assertIn("amount = row['net'] + 10", targeted)
        self.assertTrue(any("amount = row['net'] + 10" in prior[start:end] for start, end in spans))
        self.assertEqual(original_failure_line(body, "import csv\n" + body, 2), 3)
        self.assertIsNone(original_failure_line(body, body + body, 2))
        self.assertIsNone(original_failure_line(body, "result = {}", 2))

    def run_plan(self, *, first=_VALID, output_count=12, runtime_error=None, writer_error=None,
                 oracle=None, after_oracle=None, hidden_candidate=None, hidden_reason=None,
                 provider=None, model=None, structured=False, runtime_feedback=None):
        frontier = FixtureFrontier(first, output_count, provider=provider, model=model)
        phases = []
        workspace = SimpleNamespace(root=Path("/fixture"))
        prepared = SimpleNamespace(prompt="Complete synthetic input schemas and rules", inputs={})
        harness = Harness(None, frontier, None, max_calls=2)

        def execute(*_args):
            if len(frontier.calls) == 1 and runtime_error is not None:
                return runtime_error
            return CommandResult(0, "{}")

        def verify(*_args):
            if len(frontier.calls) == 1 and oracle is not None:
                if isinstance(oracle, Exception):
                    raise oracle
                return oracle
            return CommandResult(0, "")

        def apply(_workspace, _prepared, _result, verifier):
            first = len(frontier.calls) == 1
            if first and writer_error is not None:
                raise writer_error
            result = verifier()
            if result["code"] != 0:
                raise ValueError(_PRIVATE)
            if first and after_oracle is not None:
                raise after_oracle
            return ["fixture.csv", "fixture.json"]

        with patch("mygalia.harness.run_records_program", side_effect=execute), \
                patch("mygalia.harness.apply_records_plan", side_effect=apply):
            result = harness._try_records_plan(workspace, prepared, SimpleNamespace(run=verify), phases,
                                               attempts=2, input_bytes=8000, masker=None, limits={})
        self.assertEqual(result, "verified")
        self.assertEqual(len(phases), 2)
        self.assertEqual(phases[1]["action"], "verified")
        self.assertTrue(phases[1]["oracle_called"])
        self.assertEqual(phases[1]["oracle_exit"], 0)
        self.assertNotIn(_PRIVATE, json.dumps(phases))
        self.assertNotIn(_PRIVATE, frontier.calls[1])
        for options in frontier.options:
            self.assertEqual(options.get("format_schema"), WORKBOOK_PROGRAM_FORMAT if structured else None)
        if runtime_feedback:
            self.assertIn(runtime_feedback, frontier.calls[1])
        if hidden_candidate is not None:
            self.assertNotIn(hidden_candidate, frontier.calls[1])
            self.assertNotIn("prior_candidate_shown", phases[1])
            self.assertEqual(phases[1]["prior_candidate_mode"], hidden_reason)
            self.assertIn("Use the declared input paths", frontier.calls[1])
        return phases[0]

    def test_missing_and_incomplete_source_are_distinguished_from_syntax(self):
        for reply, count, reason in (
            ("", 12, "source_missing"),
            ("", FixtureFrontier.output_tokens, "source_incomplete"),
            ("```python\n" + _PRIVATE, 12, "source_incomplete"),
            ("answer = (" + repr(_PRIVATE), 12, "source_incomplete"),
            ("if " + repr(_PRIVATE) + "\n    pass", 12, "source_syntax"),
            (json.dumps({"incorrect_field": _PRIVATE}), 12, "source_envelope"),
        ):
            with self.subTest(reply=reply[:10], count=count):
                turn = self.run_plan(first=reply, output_count=count)
                self.assertEqual((turn["rejected_stage"], turn["rejection"]), ("proposal", reason))
                self.assertFalse(turn["oracle_called"])
                self.assertNotIn("runtime_exit", turn)
                self.assertEqual(turn.get("output_cap_reached", False), count == FixtureFrontier.output_tokens)

    def test_structured_providers_require_the_program_envelope_and_keep_legacy_others(self):
        for provider, model in (("anthropic", "claude-haiku-5-5"), ("ollama", "local")):
            with self.subTest(provider=provider):
                turn = self.run_plan(first=_VALID, provider=provider, model=model, structured=True)
                self.assertEqual(turn["rejection"], "source_envelope")
                self.assertEqual(turn["source_detail"], "structured_json")
                self.assertNotIn("runtime_exit", turn)
        turn = self.run_plan(first=_VALID, provider="openai", model="fixture",
                             runtime_error=CommandResult(2, "Records program failed (TypeError)"))
        self.assertEqual(turn["rejection"], "runtime_type")

    def test_structured_python_can_be_incomplete_without_reaching_the_output_cap(self):
        turn = self.run_plan(first=json.dumps({"program": "answer = ("}), provider="anthropic",
                             model="claude-haiku-5-5", structured=True)
        self.assertEqual(turn["rejection"], "source_incomplete")
        self.assertEqual(turn["source_detail"], "python_syntax")
        self.assertNotIn("output_cap_reached", turn)

    def test_runtime_supplies_only_allowlisted_syntax_guidance(self):
        for diagnostic, detail, hint in (
            ("Records program imports must precede the calculation", "imports", "Move allowed imports to the top"),
            ("A records helper module is unavailable", "imports", "Use only collections, datetime or decimal"),
            ("Records import unavailable: re", "import_re", "Use split, splitlines, startswith"),
            ("Records attribute unavailable: partition", "attribute_partition", "Use split(separator, 1)"),
            ("Unavailable records syntax: Try", "exception_handler", "Replace try/except with explicit checks"),
            ("Only plain f-string interpolation is available", "format_specifier", "Remove f-string format specifiers"),
            ("Unavailable records syntax: " + _PRIVATE, None, "Use plain Python functions and loops"),
        ):
            with self.subTest(detail=detail):
                turn = self.run_plan(runtime_error=CommandResult(2, diagnostic), runtime_feedback=hint)
                self.assertEqual(turn["rejection"], "runtime_syntax")
                self.assertEqual(turn.get("runtime_detail"), detail)

    def test_runtime_type_guidance_identifies_the_class_without_local_values(self):
        for error, detail, hint in (
            ("KeyError", "missing_key", "Use exact input paths and column names"),
            ("IndexError", "index_out_of_range", "Check list lengths"),
            ("TypeError", "type_mismatch", "Follow json_field_types when present"),
        ):
            with self.subTest(error=error):
                turn = self.run_plan(runtime_error=CommandResult(2, f"Records program failed ({error})"),
                                     runtime_feedback=hint)
                self.assertEqual(turn["rejection"], "runtime_type")
                self.assertEqual(turn.get("runtime_detail"), detail)

    def test_runtime_categories_only_use_closed_diagnostics(self):
        for outcome, reason in (
            (CommandResult(2, "Unavailable records syntax: ClassDef\n"), "runtime_syntax"),
            (CommandResult(2, "Records program syntax error on line 4\n"), "runtime_syntax"),
            (CommandResult(2, "Records program failed (NameError)\n"), "runtime_name"),
            (CommandResult(2, "Records name unavailable: format\n"), "runtime_name"),
            (CommandResult(2, "Records name unavailable: unknown at line 27\n"), "runtime_name"),
            (CommandResult(2, "Records program failed (TypeError) at line 9\n"), "runtime_type"),
            (CommandResult(2, f"Records name unavailable: {_PRIVATE}\n"), "runtime_other"),
            (CommandResult(2, "Records program failed (KeyError)\n"), "runtime_type"),
            (CommandResult(2, "Records program failed (InvalidOperation)\n"), "runtime_value"),
            (CommandResult(2, "Return a result with rows as a list and summary as an object\n"), "runtime_result"),
            (CommandResult(124, _PRIVATE, timed_out=True), "runtime_limit"),
            (CommandResult(-signal.SIGXCPU, _PRIVATE), "runtime_limit"),
            (CommandResult(1, _PRIVATE), "runtime_other"),
        ):
            with self.subTest(reason=reason):
                turn = self.run_plan(runtime_error=outcome)
                self.assertEqual((turn["rejected_stage"], turn["rejection"]), ("runtime", reason))
                self.assertEqual(turn["runtime_exit"], outcome.code)
                self.assertFalse(turn["oracle_called"])

    def test_outputs_rejected_before_oracle_never_claim_an_oracle_refusal(self):
        for error, reason in (
            (ValueError(_PRIVATE), "output_validation"),
            (OSError(_PRIVATE), "output_write"),
            (RecordsPlanOutputError("output_row_keys"), "output_row_keys"),
        ):
            with self.subTest(reason=reason):
                turn = self.run_plan(writer_error=error)
                self.assertEqual((turn["rejected_stage"], turn["rejection"]), ("pre_oracle", reason))
                self.assertFalse(turn["oracle_called"])
                self.assertNotIn("oracle_exit", turn)

    def test_oracle_and_commit_outcomes_preserve_only_status(self):
        for outcome, reason in ((CommandResult(1, _PRIVATE), "oracle_rejected"),
                                (CommandResult(124, _PRIVATE, timed_out=True), "oracle_unavailable"),
                                (OSError(_PRIVATE), "oracle_unavailable")):
            with self.subTest(reason=reason):
                turn = self.run_plan(oracle=outcome)
                self.assertEqual((turn["rejected_stage"], turn["rejection"]), ("oracle", reason))
                self.assertTrue(turn["oracle_called"])
                self.assertEqual(turn.get("oracle_exit"), getattr(outcome, "code", None))
        turn = self.run_plan(after_oracle=ValueError(_PRIVATE))
        self.assertEqual((turn["rejected_stage"], turn["rejection"]), ("commit", "output_commit"))
        self.assertEqual(turn["oracle_exit"], 0)

    def test_rollback_error_remains_fatal(self):
        with self.assertRaises(RecordsPlanRollbackFailed):
            self.run_plan(writer_error=RecordsPlanRollbackFailed(_PRIVATE))

    def test_records_retry_omits_a_candidate_that_is_too_large_or_contains_a_secret(self):
        fixtures = (("oversized-source" * 500, "budget"), ("Bearer " + "FAKE" * 8, "private"))
        for marker, reason in fixtures:
            with self.subTest(reason=reason):
                self.run_plan(first=f"note = {marker!r}", hidden_candidate=marker, hidden_reason=reason,
                              runtime_error=CommandResult(2, "Records program failed (NameError)\n"))

    def test_exact_patch_rejects_an_anchor_outside_shown_excerpts(self):
        hidden = "hidden = 1"
        visible = "visible = 2"
        prior = hidden + "\n" + visible
        spans = ((len(hidden) + 1, len(prior)),)
        for old in (hidden, prior):
            reply = json.dumps({"edits": [{"old": old, "new": "visible = 3"}]})
            with self.subTest(old=old), self.assertRaisesRegex(_RecordsProposalError, "source_patch"):
                _program_retry_source(reply, prior, shown_spans=spans)

    def test_records_stops_after_two_failed_proposals_even_with_a_larger_attempt_budget(self):
        frontier = FixtureFrontier(_VALID, 12)
        harness = Harness(None, frontier, None, max_calls=20)
        workspace = SimpleNamespace(root=Path("/fixture"))
        prepared = SimpleNamespace(prompt="Complete synthetic input schemas and rules", inputs={})
        phases = []
        failure = CommandResult(2, "Records program failed (TypeError)\n")
        with patch("mygalia.harness.run_records_program", return_value=failure):
            status = harness._try_records_plan(workspace, prepared, None, phases, attempts=20,
                                               input_bytes=8000, masker=None, limits={})
        self.assertEqual(status, "rejected")
        self.assertEqual(len(frontier.calls), 2)
        self.assertEqual([turn["rejection"] for turn in phases], ["runtime_type", "runtime_type"])

    def test_records_allows_third_try_after_a_specific_draft_format_rejection(self):
        frontier = FixtureFrontier(_VALID, 12)
        harness = Harness(None, frontier, None, max_calls=4)
        workspace = SimpleNamespace(root=Path("/fixture"))
        prepared = SimpleNamespace(prompt="Complete synthetic input schemas and rules", inputs={})
        phases = []
        malformed = RecordsPlanOutputError("output_draft_format", draft_detail="envelope",
                                            draft_hint="Return exactly the headers and sections fields")

        def verify(*_args):
            return CommandResult(0, "")

        def apply(_workspace, _prepared, _result, verifier):
            if len(frontier.calls) == 2:
                raise malformed
            return verifier()

        with (patch("mygalia.harness.run_records_program", side_effect=[
                CommandResult(2, "A records attribute is unavailable\n"),
                CommandResult(0, "{}"), CommandResult(0, "{}"),
        ]), patch("mygalia.harness.apply_records_plan", side_effect=apply)):
            status = harness._try_records_plan(workspace, prepared, SimpleNamespace(run=verify), phases,
                                               attempts=3, input_bytes=8000, masker=None, limits={})
        self.assertEqual(status, "verified")
        self.assertEqual([turn["action"] for turn in phases], ["rejected", "rejected", "verified"])
        self.assertEqual(phases[1]["draft_detail"], "envelope")
        self.assertFalse(phases[1]["oracle_called"])
        self.assertIn("Return exactly the headers and sections fields", frontier.calls[2])

    def test_vorace_reserves_a_third_try_after_records_reaches_a_runtime_value(self):
        for vorace, expected in ((False, "rejected"), (True, "verified")):
            with self.subTest(vorace=vorace):
                frontier = FixtureFrontier(_VALID, 12)
                harness = Harness(None, frontier, None, max_calls=4)
                workspace = SimpleNamespace(root=Path("/fixture"))
                prepared = SimpleNamespace(prompt="Complete synthetic input schemas and rules", inputs={})
                phases = []
                with (patch("mygalia.harness.run_records_program", side_effect=[
                    CommandResult(2, "A records attribute is unavailable\n"),
                    CommandResult(2, "Records program failed (TypeError)\n"),
                    CommandResult(0, "{}"),
                ]), patch("mygalia.harness.apply_records_plan")):
                    status = harness._try_records_plan(workspace, prepared, None, phases, attempts=3,
                                                       input_bytes=8000, masker=None, limits={}, vorace=vorace)
                self.assertEqual(status, expected)
                self.assertEqual(len(phases), 3 if vorace else 2)
                if vorace:
                    self.assertIn("Follow json_field_types", frontier.calls[2])


if __name__ == "__main__":
    unittest.main()
