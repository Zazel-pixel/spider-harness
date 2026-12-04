import json
import unittest
from unittest.mock import patch

from mygalia import cocoon


class CocoonTests(unittest.TestCase):
    def test_auto_exposes_domain_and_public_signals_without_input_content(self):
        code = cocoon.resolve_cocoon("auto", "Fix a parser bug and run the unit tests.", ["parser.py"])
        self.assertEqual(code.effective_mode, "partial")
        self.assertFalse(code.is_enterprise)
        office = cocoon.resolve_cocoon("auto", "Update the totals.", ["stores/private-accounts.XLSX"])
        self.assertEqual(office.effective_mode, "partial")
        self.assertEqual(office.domain, "spreadsheet")
        self.assertEqual(office.report()["matched_signals"], ["file:.xlsx"])
        pii = cocoon.resolve_cocoon("auto", "Notify contact@example.test.")
        self.assertEqual(pii.domain, "personal_data")
        self.assertEqual(pii.report()["matched_signals"], ["pattern:email"])
        self.assertNotIn("example.test", json.dumps(pii.report()))

    def test_auto_reads_a_bounded_prefix_of_the_existing_file_names(self):
        def names():
            for index in range(cocoon.MAX_CLASSIFICATION_PATHS):
                yield f"module_{index}.py"
            raise AssertionError("Cocoon requested more of the manifest than its configured bound")

        self.assertEqual(cocoon.resolve_cocoon("auto", "Read this.", names()).effective_mode, "partial")

    def test_profiles_choose_auto_behavior_without_overriding_explicit_modes(self):
        code = cocoon.resolve_cocoon("auto", "Edit invoice files.", ["table.csv"], profile="code")
        self.assertEqual((code.domain, code.effective_mode, code.is_enterprise), ("code", "partial", False))
        self.assertEqual(code.report()["matched_signals"], ["profile:code"])
        enterprise = cocoon.resolve_cocoon("auto", "Fix a parser bug.", profile="enterprise")
        self.assertEqual((enterprise.domain, enterprise.effective_mode), ("enterprise", "partial"))
        self.assertEqual(enterprise.report()["profile"], "enterprise")
        finance = cocoon.resolve_cocoon("auto", "Résumer les factures.", profile="enterprise")
        self.assertEqual((finance.domain, finance.effective_mode), ("finance", "partial"))
        for profile in ("code", "enterprise"):
            for mode in ("partial", "full", "false"):
                with self.subTest(profile=profile, mode=mode):
                    result = cocoon.resolve_cocoon(mode, "Fix a parser bug.", profile=profile)
                    self.assertEqual(result.effective_mode, mode)
        with self.assertRaisesRegex(ValueError, "Expected auto, code, or enterprise"):
            cocoon.resolve_cocoon("auto", "Fix a parser bug.", profile="unknown")

    def test_masks_personal_values_and_repeated_mentions_across_structured_data(self):
        name = "Chloé D'Amboise"
        email = "chloe@example.test"
        phone = "+1 202 555 0146"
        account = "DE89 3704 0044 0532 0130 00"
        address = "12 rue des Lilas"
        data = {
            "instruction": f"Keep the original title used for {name}.",
            "evidence": f"Client: {name}\nCourriel: {email}\nTéléphone: {phone}\nIBAN: {account}\nAdresse: {address}",
            "index": {email: [phone, True, 27, None]},
        }
        redactor = cocoon.CocoonRedactor()
        masked = redactor.mask(data)
        serialized = json.dumps(masked, ensure_ascii=False)
        for value in (name, email, phone, account, address):
            self.assertNotIn(value, serialized)
        self.assertIn("Client: __COCOON_", masked["evidence"])
        self.assertIn(redactor.mask_text(name), masked["instruction"])
        self.assertEqual(masked, redactor.mask(data))
        self.assertEqual(redactor.restore(json.loads(serialized)), data)

    def test_restores_only_placeholders_issued_in_the_same_execution(self):
        first = cocoon.CocoonRedactor()
        second = cocoon.CocoonRedactor()
        source = "Email: contact@example.test."
        encoded = first.mask_text(source)
        self.assertNotEqual(first.mask_text(source), second.mask_text(source))
        self.assertEqual(first.restore_text(encoded), source)
        self.assertEqual(second.restore_text(encoded), encoded)
        self.assertEqual(first.mask_text("Release 2026-12-02, HTTP 204."), "Release 2026-12-02, HTTP 204.")

    def test_preexisting_literal_alias_survives_masking_and_restoration(self):
        with patch.object(cocoon, "token_hex", return_value="0123456789abcdef"):
            redactor = cocoon.CocoonRedactor()
        literal = "__COCOON_0123456789abcdef_1__"
        email = "person@example.test"
        raw = {"memo": f"Keep the identifier prefix{literal}suffix.", literal: email}
        masked = redactor.mask(raw)
        self.assertNotIn(literal, json.dumps(masked))
        self.assertNotIn(email, json.dumps(masked))
        self.assertEqual(redactor.restore(masked), raw)
        issued = redactor.mask_text(email)
        later = {"model_alias_as_literal": f"prefix{issued}suffix"}
        self.assertNotIn(issued, json.dumps(redactor.mask(later)))
        self.assertEqual(redactor.restore(redactor.mask(later)), later)
        self.assertEqual(redactor.restore_text(issued), email)
        with self.assertRaisesRegex(cocoon.CocoonLimitError, "fields collide"):
            redactor.restore({issued: 1, email: 2})

    def test_bounds_fail_closed_on_untransformable_values(self):
        redactor = cocoon.CocoonRedactor()
        with patch.object(cocoon, "MAX_PII_VALUES", 1):
            with self.assertRaisesRegex(cocoon.CocoonLimitError, "distinct-value"):
                redactor.mask(["first@example.test", "second@example.test"])
            self.assertEqual(redactor.redacted_count, 0)
        with patch.object(cocoon, "MAX_COCOON_BYTES", 7):
            with self.assertRaisesRegex(cocoon.CocoonLimitError, "text limit"):
                redactor.mask_text("éééé")
        with patch.object(cocoon, "MAX_COCOON_DEPTH", 2):
            with self.assertRaisesRegex(cocoon.CocoonLimitError, "nesting"):
                redactor.mask([[["example"]]])
        with self.assertRaisesRegex(cocoon.CocoonLimitError, "oversized value"):
            redactor.mask_text("Name: Alice " + "x" * cocoon.MAX_PII_VALUE_BYTES)
