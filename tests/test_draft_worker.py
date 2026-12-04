import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from mygalia.cocoon import CocoonRedactor
from mygalia.models import LocalOutputLimit, ModelError, Usage
from mygalia.records_runtime import WORKBOOK_PROGRAM_FORMAT
from mygalia.workers import Workers


class DraftWorkerTests(unittest.TestCase):
    schema = {"type": "object", "properties": {"rows": {"type": "array"}}}

    def setUp(self):
        self.sandbox = Mock()
        self.workers = Workers(self.sandbox, Path("spider"), Path("tarantula"),
                               model="base:latest", repair_model="repair:latest", steps=12,
                               timeout=75, context=7500)
        transport = patch("mygalia.workers.http_json")
        self.http = transport.start()
        self.addCleanup(transport.stop)
        self.http.return_value = self.response('{"rows":[]}')

    @staticmethod
    def response(content, **fields):
        return {"message": {"content": content}, "prompt_eval_count": 13, "eval_count": 5,
                **fields}

    def test_one_loopback_call_uses_initial_model_schema_and_bounds(self):
        self.workers.model = self.workers.repair_model
        for configured, supplied, expected in ((75, None, 40), (75, 120, 40), (75, 9.5, 9.5), (11, 35, 11)):
            with self.subTest(configured=configured, supplied=supplied):
                self.http.reset_mock()
                self.workers.timeout = configured
                usage = Usage(calls=2, input=7, output=8)
                self.assertEqual(self.workers.draft_chat("system", "request", self.schema,
                                                        usage=usage, timeout=supplied), '{"rows":[]}')
                self.http.assert_called_once_with(
                    "http://127.0.0.1:11434/api/chat",
                    {"model": "base:latest", "messages": [{"role": "system", "content": "system"},
                                                            {"role": "user", "content": "request"}],
                     "format": self.schema, "stream": False, "think": False,
                     "options": {"num_ctx": 7500, "num_predict": 640, "temperature": 0.1}},
                    timeout=expected,
                )
                self.assertEqual(usage, Usage(calls=3, input=20, output=13))
        self.sandbox.run.assert_not_called()

    def test_failed_transport_and_missing_counts_are_measured_as_uncertain(self):
        self.http.side_effect = [ModelError("offline"), {"eval_count": 1}]
        usage = Usage()
        for attempt in (1, 2):
            with self.assertRaises(ModelError):
                self.workers.draft_chat("system", "request", self.schema, usage=usage)
            self.assertEqual(self.http.call_count, attempt)
            self.assertEqual(usage, Usage(calls=attempt, uncertain=attempt))

    def test_workbook_program_has_a_separate_bounded_output_window(self):
        response = '{"program":"result = {\\"groups\\":[]}" }'
        self.http.return_value = self.response(response, eval_count=2400)
        usage = Usage()
        self.assertEqual(self.workers.workbook_program_chat("system", "request", usage=usage), response)
        self.assertEqual(self.http.call_args.args[1]["options"]["num_predict"], 3072)
        self.assertEqual(self.http.call_args.kwargs["timeout"], 65)
        self.assertEqual(usage, Usage(calls=1, input=13, output=2400))

    def test_records_program_uses_one_bounded_loopback_call_and_keeps_source_aliases(self):
        self.workers.model = self.workers.repair_model
        system = "Policy contact: plan-system@example.invalid"
        prompt = "Policy contact: plan-queue@example.invalid"
        masker = CocoonRedactor()
        usage = Usage()

        def masked_response(url, payload, *, timeout):
            self.assertEqual(url, "http://127.0.0.1:11434/api/chat")
            self.assertEqual(timeout, 65)
            self.assertEqual(payload["model"], "base:latest")
            self.assertNotIn("format", payload)
            self.assertEqual(payload["options"], {"num_ctx": 7500, "num_predict": 1600, "temperature": 0})
            self.assertFalse(payload["stream"])
            self.assertFalse(payload["think"])
            self.assertNotIn("example.invalid", json.dumps(payload))
            self.assertEqual([message["role"] for message in payload["messages"]], ["system", "user"])
            system_alias, queue_alias = (message["content"].split()[-1] for message in payload["messages"])
            self.assertNotEqual(system_alias, queue_alias)
            return self.response(f"target = {queue_alias!r}\nresult = {{}}", eval_count=1300)

        self.http.side_effect = masked_response
        raw = self.workers.records_program_chat(system, prompt, usage=usage, masker=masker, timeout=100)
        self.assertIn("__COCOON_", raw)
        self.assertNotIn("example.invalid", raw)
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(usage, Usage(calls=1, input=13, output=1300))
        self.sandbox.run.assert_not_called()

    def test_records_program_rejects_truncation_with_metered_usage(self):
        self.http.return_value = self.response("result = {}", eval_count=1600, done_reason="length")
        usage = Usage()
        with self.assertRaisesRegex(LocalOutputLimit, "records program reached its output limit"):
            self.workers.records_program_chat("system", "request", usage=usage, timeout=7)
        self.assertEqual(self.http.call_args.kwargs["timeout"], 7)
        self.assertEqual(usage, Usage(calls=1, input=13, output=1600))

    def test_metered_truncation_or_missing_content_rejects_the_draft(self):
        self.http.side_effect = [self.response('{}', done_reason="length"),
                                 self.response('{}', eval_count=641), self.response(None)]
        usage = Usage()
        for expected in ("output limit", "output limit", "contain text"):
            with self.assertRaisesRegex(ModelError, expected):
                self.workers.draft_chat("system", "request", self.schema, usage=usage)
        self.assertEqual(usage, Usage(calls=3, input=39, output=651))

    def test_cocoon_masks_both_roles_and_restores_decoded_json(self):
        system = "Policy contact: sys@example.com"
        prompt = "Send to: queue@example.net"

        def masked_response(_url, payload, **_kwargs):
            serialized = json.dumps(payload)
            self.assertNotIn("sys@example.com", serialized)
            self.assertNotIn("queue@example.net", serialized)
            system_alias, queue_alias = (message["content"].split()[-1] for message in payload["messages"])
            self.assertNotEqual(system_alias, queue_alias)
            raw = json.dumps({"rows": [{system_alias: f'"{queue_alias}"\n'}]})
            return self.response(f"```json\n{raw}\n```")

        self.http.side_effect = masked_response
        raw = self.workers.draft_chat(system, prompt, self.schema, usage=Usage(), masker=CocoonRedactor())
        self.assertEqual(json.loads(raw), {"rows": [{"sys@example.com": '"queue@example.net"\n'}]})

    def test_cocoon_does_not_restore_invalid_or_ambiguous_raw_json(self):
        invalid_outputs = ('{"rows":', '{"rows":[],"rows":[]}')
        self.http.side_effect = [self.response(raw) for raw in invalid_outputs]
        masker = Mock(wraps=CocoonRedactor())
        for invalid in invalid_outputs:
            self.assertEqual(self.workers.draft_chat("system", "request", self.schema,
                                                    usage=Usage(), masker=masker), invalid)
        masker.restore.assert_not_called()

    def test_invalid_timeout_is_rejected_before_provider_attempt(self):
        usage = Usage()
        for invalid in (False, 0, -1, float("nan"), float("inf")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.workers.draft_chat("system", "request", self.schema, usage=usage, timeout=invalid)
        self.http.assert_not_called()
        self.assertEqual(usage, Usage())


if __name__ == "__main__":
    unittest.main()
