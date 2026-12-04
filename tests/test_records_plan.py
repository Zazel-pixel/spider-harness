import csv
from decimal import Decimal
from email import policy
from email.parser import BytesParser
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from mygalia import records_plan
from mygalia.workspace import Workspace
from test_records_allocation import _SCOPE as ALLOCATION_SCOPE
from test_records_payout import _SCOPE as PAYOUT_SCOPE


class RecordsPlanTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.workspace = Workspace(self.root)
        (self.root / "source.csv").write_text("id,revision\nPRIVATE-ROW-781,0009\n")
        (self.root / "lookup.json").write_text(
            '[{"key":"PRIVATE-JSON-552","active":true,"amount":9007199254740992.1,'
            '"flags":[null,2,9007199254740992.2]}]\n'
        )
        (self.root / "rules.md").write_text("Reconcile all classes before publishing the two deliverables.\n")
        self.csv = self.root / "table.csv"
        self.csv.write_text("id,priority,amount\n")
        self.csv.chmod(0o640)
        self.json = self.root / "summary.json"
        self.json.write_text('{"total":"PRIVATE-STARTER-663"}\n')
        self.json.chmod(0o660)
        self.raw_scope = {
            "inputs": ["source.csv", "lookup.json"], "policies": ["rules.md"],
            "csv": self.csv.name, "json": self.json.name, "prefix_columns": {"priority": "P"},
        }
        self.scope = records_plan.parse_records_plan_scope(json.dumps(self.raw_scope))
        self.task = "Produce the complete table and a reconciled summary."
        self.original = self.state()
        self.reply = (
            '{"rows":['
            '{"priority":1,"id":"A","amount":9007199254740992.1},'
            '{"id":"B","priority":"02","amount":0},'
            '{"id":"C","priority":"P3","amount":null},'
            '{"id":"D","priority":null,"amount":1}],'
            '"summary":{"total":9007199254740992.1}}'
        )

    def state(self):
        return tuple((path.read_bytes(), path.stat().st_mode) for path in (self.csv, self.json))

    def prepare(self, scope=None):
        return records_plan.prepare_records_plan(self.workspace, scope or self.scope, self.task)

    def test_declared_calculations_expose_only_explicit_review_inputs(self):
        cases = (
            ("allocation", ALLOCATION_SCOPE, ["requests.csv", "limits.json"]),
            ("payout", PAYOUT_SCOPE, ["register.csv", "contracts.json", "movements.csv"]),
        )
        for calculation, declaration, paths in cases:
            with self.subTest(calculation=calculation):
                for path in paths:
                    content = '[{"id":"PRIVATE-REVIEW-VALUE"}]' if path.endswith(".json") else "id\nPRIVATE-REVIEW-VALUE\n"
                    (self.root / path).write_text(content)
                self.csv.write_text(",".join(declaration["columns"]) + "\n")
                scope = self.raw_scope | {"inputs": paths, "prefix_columns": {}, calculation: declaration}
                parsed_default = records_plan.parse_records_plan_scope(json.dumps(scope))
                self.assertNotIn("review_inputs", parsed_default)
                default = self.prepare(parsed_default)
                self.assertEqual(default.review_inputs, ())
                for selection in ([], [paths[-1]], [paths[-1], paths[0]]):
                    parsed = records_plan.parse_records_plan_scope(json.dumps(scope | {"review_inputs": selection}))
                    self.assertEqual(parsed["review_inputs"], selection)
                    prepared = self.prepare(parsed)
                    self.assertEqual(prepared.review_inputs, tuple(selection))
                    self.assertEqual(prepared.prompt, default.prompt)
                    self.assertNotIn("PRIVATE-REVIEW-VALUE", prepared.prompt)

    def test_review_inputs_reject_undeclared_duplicate_and_malformed_paths(self):
        scope = self.raw_scope | {"inputs": ["requests.csv", "limits.json"], "allocation": ALLOCATION_SCOPE}
        invalid = (None, "requests.csv", ["requests.csv", "requests.csv"], ["missing.csv"],
                   ["./requests.csv"], [self.csv.name], ["rules.md"], [["requests.csv"]])
        for selection in invalid:
            with self.subTest(selection=selection), self.assertRaisesRegex(ValueError, "distinct declared input paths"):
                records_plan.parse_records_plan_scope(json.dumps(scope | {"review_inputs": selection}))

    def test_review_inputs_require_a_declared_calculation_even_when_empty(self):
        self.assertEqual(self.prepare().review_inputs, ())
        for selection in ([], ["source.csv"]):
            with self.subTest(selection=selection), self.assertRaisesRegex(ValueError, "requires a declared calculation"):
                records_plan.parse_records_plan_scope(json.dumps(self.raw_scope | {"review_inputs": selection}))

    def test_prepared_prompt_uses_complete_policies_and_schema_without_records(self):
        plan = self.prepare()
        self.assertIn(self.task, plan.prompt)
        self.assertIn((self.root / "rules.md").read_text(), plan.prompt)
        self.assertIn('"csv_columns":["id","priority","amount"]', plan.prompt)
        self.assertIn('"prefix_columns":{"priority":"P"}', plan.prompt)
        self.assertIn('result = {"rows": [...], "summary": {...}}', plan.prompt)
        self.assertIn('"json_field_types":{"lookup.json":{"key":["str"],"active":["bool"],'
                      '"amount":["str"],"flags":["list"]}}', plan.prompt)
        self.assertIn("JSON decimals are exact strings.", plan.prompt)
        self.assertIn("The writer adds the prefix when needed.", plan.prompt)
        self.assertNotIn("An email input", plan.prompt)
        self.assertNotIn("PRIVATE-", plan.prompt)
        self.assertNotIn("9007199254740992", plan.prompt)
        self.assertEqual(plan.inputs["source.csv"], [{"id": "PRIVATE-ROW-781", "revision": "0009"}])
        self.assertEqual(plan.inputs["lookup.json"], [{
            "key": "PRIVATE-JSON-552", "active": True, "amount": "9007199254740992.1",
            "flags": [None, 2, "9007199254740992.2"],
        }])

    def test_json_type_hints_include_optional_fields_without_values_and_remain_bounded(self):
        (self.root / "lookup.json").write_text('[{"rank":2,"name":"PRIVATE-VALUE"},{"rank":null},{"name":false}]')
        plan = self.prepare()
        self.assertIn('"rank":["int","missing","null"]', plan.prompt)
        self.assertIn('"name":["bool","missing","str"]', plan.prompt)
        self.assertNotIn("PRIVATE-VALUE", plan.prompt)
        with patch.object(records_plan, "_JSON_TYPE_BYTES", 1):
            bounded = self.prepare()
        self.assertNotIn("json_field_types", bounded.prompt)
        self.assertIn((self.root / "rules.md").read_text(), bounded.prompt)
        self.assertEqual(bounded.inputs, plan.inputs)

    def test_csv_shape_hints_report_lexical_forms_without_transmitting_values(self):
        (self.root / "source.csv").write_text(
            "id,rank,cutoff,logged,day,amount\n"
            "PRIVATE-NAME,0009,09:19,2039-10-25T06:42Z,2042-06-08,4.52\n"
            "PRIVATE-OTHER,,11:37:31,2039-10-25T06:42,2042-06-09,pending\n"
        )
        plan = self.prepare()
        start = plan.prompt.index("Input schemas and fixed output paths:\n")
        serialized = plan.prompt[start:].split("\n")[1]
        schema = json.loads(serialized)
        self.assertEqual(schema["csv_field_shapes"], {"source.csv": {
            "rank": ["blank", "integer"], "cutoff": ["clock_hh_mm", "clock_other"],
            "logged": ["timestamp_naive", "timestamp_zoned"],
            "day": ["date"], "amount": ["decimal", "text"],
        }})
        for private in ("PRIVATE-NAME", "0009", "09:19", "2039-10-25", "2042-06-08", "4.52", "pending"):
            self.assertNotIn(private, plan.prompt)
        self.assertEqual(plan.inputs["source.csv"][0]["rank"], "0009")
        with patch.object(records_plan, "_CSV_SHAPE_BYTES", 1):
            bounded = self.prepare()
        self.assertNotIn("csv_field_shapes", bounded.prompt)
        self.assertIn("json_field_types", bounded.prompt)
        self.assertEqual(bounded.inputs, plan.inputs)

    def test_helper_guidance_requires_matching_task_and_policy_language(self):
        baseline = self.prepare()
        self.assertNotIn("Local calculation hints", baseline.prompt)
        task = "Reconcile the highest revisions as of the cutoff."
        policy_text = "Allocate by priority, independently for each remaining capacity."
        (self.root / "rules.md").write_text(policy_text)
        prepared = records_plan.prepare_records_plan(self.workspace, self.scope, task)
        self.assertIn(policy_text, prepared.prompt)
        self.assertIn("prefer latest_as_of", prepared.prompt)
        self.assertIn("use allocate_integer", prepared.prompt)

    def test_writes_ordered_columns_prefixes_and_exact_numbers_before_verification(self):
        def verify():
            with self.csv.open(newline="") as stream:
                self.assertEqual(list(csv.reader(stream)), [
                    ["id", "priority", "amount"], ["A", "P1", "9007199254740992.1"],
                    ["B", "P02", "0"], ["C", "P3", ""], ["D", "", "1"],
                ])
            summary = json.loads(self.json.read_text(), parse_float=Decimal)
            self.assertEqual(summary, {"total": Decimal("9007199254740992.1")})
            return {"code": 0, "output": "verified"}

        plan = self.prepare()
        self.assertEqual(records_plan.apply_records_plan(self.workspace, plan, self.reply, verify),
                         ["table.csv", "summary.json"])
        self.assertEqual([mode for _, mode in self.state()], [mode for _, mode in self.original])

    def test_positional_csv_result_uses_header_order_and_declared_prefix(self):
        plan = self.prepare()
        reply = '{"rows":[["A",2,9007199254740992.1]],"summary":{"count":1}}'
        records_plan.apply_records_plan(self.workspace, plan, reply, lambda: {"code": 0})
        self.assertEqual(self.csv.read_text(), "id,priority,amount\nA,P2,9007199254740992.1\n")
        self.assertEqual(json.loads(self.json.read_text()), {"count": 1})

    def test_csv_and_draft_use_private_thread_and_are_checked_and_restored_together(self):
        thread = self.root / "thread.eml"
        thread.write_text("Subject: remboursement\n\nPRIVATE-THREAD-94\n", encoding="utf-8")
        draft = self.root / "client.eml"
        draft.write_text("Subject: draft\n\nOriginal\n", encoding="utf-8")
        draft.chmod(0o640)
        scope = {key: value for key, value in self.raw_scope.items() if key != "json"}
        scope["inputs"] = ["source.csv", thread.name]
        scope["draft"] = {"path": draft.name, "headers": ["From", "To", "Subject"], "sections": ["Dossiers"]}
        plan = self.prepare(scope)
        self.assertIn('"thread.eml":["text"]', plan.prompt)
        self.assertIn("An email input is one local row", plan.prompt)
        self.assertNotIn("JSON decimals", plan.prompt)
        self.assertNotIn("PRIVATE-", plan.prompt)
        self.assertEqual(plan.inputs[thread.name], [{"text": thread.read_text(encoding="utf-8")}])
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.prepare({**scope, "json": self.json.name})
        with self.assertRaisesRegex(ValueError, "non-MIME"):
            self.prepare({**scope, "draft": {**scope["draft"], "headers": ["Content-Type"]}})

        headers = ["Service <service@example.org>", "Client <client@example.org>", "Règlement"]
        result = {"rows": [["A", 2, 3495]], "summary": {
            "headers": headers, "sections": ["Le dossier A alloue 34,95 €."],
        }}
        reply = json.dumps(result)
        paths = (self.csv, draft, thread, self.json)
        before = [(path.read_bytes(), path.stat().st_mode) for path in paths]

        def verify(code):
            message = BytesParser(policy=policy.default).parsebytes(draft.read_bytes())
            self.assertEqual(str(message["Subject"]), "Règlement")
            self.assertEqual(message["To"].addresses[0].addr_spec, "client@example.org")
            self.assertEqual(message.get_content_type(), "text/plain")
            self.assertEqual(message.get_content().strip(), "Le dossier A alloue 34,95 €.")
            self.assertEqual(self.csv.read_text(), "id,priority,amount\nA,P2,3495\n")
            return {"code": code, "output": "CSV and draft disagreed on eligibility"}

        with self.assertRaisesRegex(ValueError, "disagreed"):
            records_plan.apply_records_plan(self.workspace, plan, reply, lambda: verify(1))
        self.assertEqual([(path.read_bytes(), path.stat().st_mode) for path in paths], before)
        headers[1] += "\nBcc: other@example.org"
        unused = Mock()
        with self.assertRaises(records_plan.RecordsPlanOutputError) as rejected:
            records_plan.apply_records_plan(self.workspace, plan, json.dumps(result), unused)
        self.assertEqual(rejected.exception.reason, "output_draft_format")
        self.assertEqual(rejected.exception.draft_detail, "header_control")
        self.assertIn("the To header on one line", rejected.exception.hint)
        self.assertNotIn("other@example.org", rejected.exception.hint)
        self.assertEqual([(path.read_bytes(), path.stat().st_mode) for path in paths], before)
        unused.assert_not_called()
        self.assertEqual(records_plan.apply_records_plan(self.workspace, plan, reply, lambda: verify(0)),
                         [self.csv.name, draft.name])
        self.assertEqual([path.stat().st_mode for path in paths], [mode for _, mode in before])
        self.assertEqual(thread.read_bytes(), before[2][0])
        self.assertEqual(self.json.read_bytes(), before[3][0])

    def test_oracle_rejection_and_second_write_failure_restore_both_files(self):
        plan = self.prepare()

        def reject():
            self.assertNotEqual(self.state()[0], self.original[0])
            self.assertNotEqual(self.state()[1], self.original[1])
            return {"code": 1, "output": "The totals differ."}

        with self.assertRaisesRegex(ValueError, "totals differ"):
            records_plan.apply_records_plan(self.workspace, plan, self.reply, reject)
        self.assertEqual(self.state(), self.original)

        real_replace = records_plan._replace

        def fail_second(workspace, path, *args):
            if path == self.json.name:
                raise OSError("second output could not be written")
            return real_replace(workspace, path, *args)

        verify = Mock()
        with patch.object(records_plan, "_replace", side_effect=fail_second), self.assertRaisesRegex(OSError, "second output"):
            records_plan.apply_records_plan(self.workspace, plan, self.reply, verify)
        verify.assert_not_called()
        self.assertEqual(self.state(), self.original)

    def test_failed_rollback_is_fatal_but_still_attempts_both_outputs(self):
        plan = self.prepare()
        original_images = dict(zip((self.csv.name, self.json.name), (item[0] for item in self.original), strict=True))
        real_replace = records_plan._replace

        def fail_restore(workspace, path, image, expected, limit):
            if path == self.json.name and image.data == original_images[path]:
                raise OSError("cannot restore companion")
            return real_replace(workspace, path, image, expected, limit)

        with (patch.object(records_plan, "_replace", side_effect=fail_restore),
              self.assertRaises(records_plan.RecordsPlanRollbackFailed)):
            records_plan.apply_records_plan(self.workspace, plan, self.reply, lambda: {"code": 1, "output": "red"})
        self.assertEqual(self.state()[0], self.original[0])
        self.assertNotEqual(self.state()[1], self.original[1])

    def test_stale_input_is_rejected_before_outputs_are_written(self):
        plan = self.prepare()
        policy = self.root / "rules.md"
        policy_before = policy.read_bytes()
        policy.write_bytes(policy_before + b"\n")
        verify = Mock()
        with self.assertRaisesRegex(ValueError, "changed since preparation"):
            records_plan.apply_records_plan(self.workspace, plan, self.reply, verify)
        verify.assert_not_called()
        self.assertEqual(self.state(), self.original)

    def test_keeps_externally_changed_output_and_restores_its_peer(self):
        external = b'{"external":true}\n'
        for code in (0, 1):
            with self.subTest(code=code):
                initial, mode = self.original[1]
                self.json.write_bytes(initial)
                self.json.chmod(mode & 0o777)
                plan = self.prepare()

                def changed():
                    self.json.write_bytes(external)
                    self.json.chmod(0o600)
                    return {"code": code, "output": "verification result"}

                with self.assertRaises(records_plan.RecordsPlanRollbackFailed) as rejected:
                    records_plan.apply_records_plan(self.workspace, plan, self.reply, changed)
                self.assertIn("changed externally", str(rejected.exception.__cause__))
                self.assertEqual(self.state()[0], self.original[0])
                self.assertEqual(self.json.read_bytes(), external)
                self.assertEqual(self.json.stat().st_mode & 0o777, 0o600)

    def test_rechecks_ownership_when_restoring_after_the_first_read(self):
        plan = self.prepare()
        external = b'{"late_external":true}\n'
        real_replace = records_plan._replace

        def changed_before_replace(workspace, path, image, expected, limit):
            if path == self.json.name and image.data == self.original[1][0]:
                self.json.write_bytes(external)
            return real_replace(workspace, path, image, expected, limit)

        with (patch.object(records_plan, "_replace", side_effect=changed_before_replace),
              self.assertRaises(records_plan.RecordsPlanRollbackFailed)):
            records_plan.apply_records_plan(self.workspace, plan, self.reply, lambda: {"code": 1})
        self.assertEqual(self.state()[0], self.original[0])
        self.assertEqual(self.json.read_bytes(), external)

    def test_unexpected_columns_prefix_types_and_size_are_rejected_without_writes(self):
        plan = self.prepare()
        replies = (
            ('{"rows":[{"id":"A","amount":1}],"summary":{}}', "CSV columns"),
            ('{"rows":[["A",1]],"summary":{}}', "CSV columns"),
            ('{"rows":[{"id":"A","priority":false,"amount":1}],"summary":{}}', "Prefixed"),
            ('{"rows":[{"id":"A","priority":1,"amount":[1]}],"summary":{}}', "scalar"),
            ('{"rows":[],"summary":{"total":NaN}}', "finite"),
            (json.dumps({"rows": [], "summary": {"large": "A" * 8000}}), "byte limits"),
        )
        verify = Mock()
        for reply, error in replies:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                records_plan.apply_records_plan(self.workspace, plan, reply, verify)
            self.assertEqual(self.state(), self.original)
        verify.assert_not_called()

    def test_prewrite_rejections_report_closed_reasons_without_echoing_content(self):
        plan = self.prepare()
        marker = "unexpected-private-field-or-value"
        def make(rows, summary):
            return json.dumps({"rows": rows, "summary": summary})

        replies = (
            ("output_envelope", json.dumps({"rows": [], marker: {}})),
            ("output_reply_limit", marker * 3000),
            ("output_json", '{"rows": [], "summary": {"' + marker + '": NaN}}'),
            ("output_json", '{"rows":[],"summary":{"' + marker + '":1,"' + marker + '":2}}'),
            ("output_text", make([[marker + "\ud800", 1, 0]], {})),
            ("output_rows", make(marker, {})),
            ("output_rows", make([marker], {})),
            ("output_rows_limit", make([[marker, 1, 0]] * 513, {})),
            ("output_row_width", make([[marker, 1]], {})),
            ("output_row_keys", make([{"id": marker, "priority": 1, marker: 0}], {})),
            ("output_cell_type", make([[marker, {marker: [1]}, 0]], {})),
            ("output_prefix", make([[marker, marker, 0]], {})),
            ("output_summary", make([], [marker])),
            ("output_csv_limit", make([[marker + "a" * 32768, 1, 0]], {})),
            ("output_summary_limit", make([], {marker: "a" * 8000})),
        )
        verify = Mock()
        for reason, reply in replies:
            with self.subTest(reason=reason), self.assertRaises(records_plan.RecordsPlanOutputError) as rejected:
                records_plan.apply_records_plan(self.workspace, plan, reply, verify)
            error = rejected.exception
            self.assertEqual(error.reason, reason)
            self.assertEqual(str(error), error.hint)
            self.assertLessEqual(len(error.hint.encode()), 120)
            if reason in {"output_cell_type", "output_prefix"}:
                self.assertIn("CSV column 2 (1-based)", error.hint)
            self.assertNotIn(marker, error.reason)
            self.assertNotIn(marker, error.hint)
            self.assertEqual(self.state(), self.original)
        verify.assert_not_called()

    def test_declines_symlinks_hardlinks_sensitive_paths_and_tests(self):
        link = self.root / "linked.csv"
        link.symlink_to(self.root / "source.csv")
        with self.assertRaisesRegex(ValueError, "Symlinks"):
            self.prepare({**self.scope, "inputs": [link.name]})
        link.unlink()
        os.link(self.root / "source.csv", link)
        with self.assertRaisesRegex(ValueError, "one hard link"):
            self.prepare()
        for source in ("secret-records.csv", "tests/table.csv", "../table.csv", "n\u202e.csv", "n\u2028.csv"):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "canonical"):
                records_plan.parse_records_plan_scope(json.dumps({**self.raw_scope, "inputs": [source]}))
        with self.assertRaisesRegex(ValueError, "prefix"):
            records_plan.parse_records_plan_scope(json.dumps({**self.raw_scope, "prefix_columns": {"priority": "P\u200b"}}))

    def test_declines_redacted_policies_and_schema(self):
        policy = self.root / "rules.md"
        original = policy.read_text()
        policy.write_text("Bearer " + "A" * 28 + "\n")
        with self.assertRaisesRegex(ValueError, "redacted"):
            self.prepare()
        policy.write_text(original)
        self.csv.write_text('"password = ""synthetic-placeholder""",priority,amount\n')
        with self.assertRaisesRegex(ValueError, "redacted"):
            self.prepare()
