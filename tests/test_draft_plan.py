import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from mygalia import draft_plan
from mygalia.cocoon import CocoonRedactor
from mygalia.workspace import Workspace


class DraftPlanTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.workspace = Workspace(self.root)
        self.note = self.root / "direction.md"
        self.note.write_bytes("Validation de l'offre.\r\nRéférence RD-17.\r\n".encode())
        self.mail = self.root / "received.eml"
        self.mail.write_bytes(b"To: service@example.invalid\r\n\r\nMay I confirm the meeting?\r\n")
        self.draft = self.root / "client.txt"
        self.draft.write_bytes(b"STALE-STARTER\r\n")
        self.draft.chmod(0o640)
        self.original = self.state()
        self.scope = {"inputs": [self.note.name, self.mail.name], "draft": self.draft.name,
                      "headers": ["À", "Objet"], "sections": ["salutation", "suivi"], "max_words": 4}
        self.task = "Rédige un suivi de rendez-vous en français."
        self.headers = ["client@example.invalid", "Confirmation du rendez-vous"]
        self.sections = ["Bonjour.", "Rendez-vous confirmé jeudi."]

    def state(self):
        return self.draft.read_bytes(), self.draft.stat().st_mode

    def prepare(self):
        scope = draft_plan.parse_draft_plan_scope(json.dumps(self.scope))
        return draft_plan.prepare_draft_plan(self.workspace, scope, self.task)

    def reply(self, headers=None, sections=None):
        return json.dumps({"headers": self.headers if headers is None else headers,
                           "sections": self.sections if sections is None else sections})

    def declare_recipient_source(self):
        self.task = "Rédige un suivi. Commence par « Objet: » avec la référence DR-624."
        self.scope["recipient_source"] = {"source": self.note.name, "starts_with": "Référent autorisé :"}
        self.note.write_bytes("Référent autorisé : DR-624 contact@example.invalid\r\n".encode())
        self.mail.write_bytes(b"To: service@example.invalid\r\n\r\nDR-624 former@example.invalid\r\n")

    def declare_csv_projection(self):
        table = self.root / "agenda.csv"
        table.write_bytes(("\ufeffcase,state,day,start,end,room\r\n"
                           "RD-17,cancelled,2032-02-28,10:30,11:00,Autre salle\r\n"
                           "RD-19,active,2032-02-28,08:00,09:00,Dossier concurrent\r\n"
                           'RD-17,active,2032-02-29,09:30,10:00,"Salle, côté cour"\r\n').encode())
        self.scope["inputs"].append(table.name)
        self.scope["max_words"] = 15
        self.scope["fixed_sections"] = {"suivi": {
            "source": table.name, "where": {"case": "RD-17", "state": "active"},
            "columns": {"day": "date", "start": "time", "end": "time", "room": "text"},
            "template": "Option le {day} de {start} à {end} ({room}).",
        }}
        return table

    def test_complete_ordered_source_prompt_and_exact_body_word_limit(self):
        prepared = self.prepare()
        self.assertEqual(prepared.inputs, (self.note.name, self.mail.name))
        self.assertEqual(prepared.draft, self.draft.name)
        prompt_evidence = json.loads(prepared.prompt.splitlines()[-1])
        self.assertEqual({name: text.encode() for name, text in prompt_evidence.items()},
                         {source.name: source.read_bytes() for source in (self.note, self.mail)})
        self.assertIn(self.task, prepared.prompt)
        self.assertIn('"headers": ["À", "Objet"]', prepared.prompt)
        self.assertIn('"sections": ["salutation", "suivi"]', prepared.prompt)
        self.assertNotIn("STALE-STARTER", prepared.prompt)
        expected = ("À: client@example.invalid\nObjet: Confirmation du rendez-vous\n\n"
                    "Bonjour.\n\nRendez-vous confirmé jeudi.\n").encode()

        def verify():
            self.assertEqual(self.state(), (expected, self.original[1]))
            return {"code": 0}

        self.assertEqual(draft_plan.apply_draft_plan(self.workspace, prepared, self.reply(), verify),
                         [self.draft.name])
        self.assertEqual(self.state(), (expected, self.original[1]))

    def test_named_headers_and_sections_follow_declared_display_order(self):
        prepared = self.prepare()
        named = self.reply({"Objet": self.headers[1], "À": self.headers[0]},
                           {"suivi": self.sections[1], "salutation": self.sections[0]})
        draft_plan.apply_draft_plan(self.workspace, prepared, named, lambda: {"code": 0})
        self.assertIn(b"Bonjour.\n\nRendez-vous ", self.draft.read_bytes())
        self.assertTrue(self.draft.read_text().startswith("À: client@example.invalid\nObjet: "))

    def test_explicit_subject_reference_points_to_a_single_contact_line_with_full_sources(self):
        self.task = "Rédige un suivi. Commence par « Objet: » avec la référence DR-624."
        self.mail.write_bytes(b"DR-629 external@example.invalid\r\nDR-624 contact@example.invalid\r\n"
                              b"DR-624-ARCHIVE older@example.invalid\r\n")
        with patch.object(draft_plan, "_draft_source_guide", return_value=draft_plan._DRAFT_SOURCE_GUIDE):
            baseline = self.prepare().prompt
        prompt = self.prepare().prompt
        guide, _, evidence = prompt.rpartition("\n")
        self.assertIn('Contact evidence for DR-624: "received.eml":2. Verify recipient authority.', guide)
        self.assertNotIn("contact@example.invalid", guide)
        self.assertEqual(evidence, baseline.rpartition("\n")[2])
        self.assertEqual(json.loads(evidence)[self.mail.name].encode(), self.mail.read_bytes())
        self.assertLessEqual(len(prompt.encode()), len(baseline.encode()))
        masked = CocoonRedactor().mask_text(prompt)
        self.assertNotIn("contact@example.invalid", masked)
        self.assertIn('"received.eml":2.', masked)

    def test_draft_recipient_locator_skips_ambiguous_evidence(self):
        task = "Commence par « Objet: » avec la référence DR-624."
        for content in (
            "DR-624 contact@example.invalid and other@example.invalid",
            "DR-624 contact@example.invalid\nDR-624 other@example.invalid",
            "DR-624@example.invalid",
            "DR-624\ncontact@example.invalid",
            "DR-624-ARCHIVE contact@example.invalid",
        ):
            with self.subTest(content=content):
                self.task = task
                self.mail.write_text(content)
                self.assertIn(draft_plan._DRAFT_SOURCE_GUIDE, self.prepare().prompt)
        self.task = task + " Puis « Objet: » avec la référence DR-625."
        self.mail.write_text("DR-624 contact@example.invalid")
        self.assertIn(draft_plan._DRAFT_SOURCE_GUIDE, self.prepare().prompt)

    def test_explicit_recipient_authority_inserts_the_bound_address_locally(self):
        self.declare_recipient_source()
        prepared = self.prepare()
        self.assertEqual(prepared.headers, ("À", "Objet"))
        self.assertEqual(prepared.fixed_headers, (("À", "contact@example.invalid"),))
        self.assertEqual(prepared.draft_headers, ("Objet",))
        self.assertNotIn("contact@example.invalid", CocoonRedactor().mask_text(prepared.prompt))
        authority = self.note.read_bytes()
        verify = Mock(return_value={"code": 0})

        draft_plan.apply_draft_plan(self.workspace, prepared, self.reply({"Objet": "Suivi DR-624"}), verify)

        self.assertTrue(self.draft.read_text().startswith("À: contact@example.invalid\nObjet: Suivi DR-624\n\n"))
        self.assertNotIn("former@example.invalid", self.draft.read_text())
        self.assertEqual(self.note.read_bytes(), authority)
        self.assertEqual(self.draft.stat().st_mode, self.original[1])
        verify.assert_called_once()

    def test_operator_generation_brief_is_used_only_with_the_bound_recipient(self):
        self.declare_recipient_source()
        baseline = self.prepare()
        brief = "Rédige les paragraphes éditables en français."
        self.scope["generation_brief"] = brief

        prepared = self.prepare()

        self.assertTrue(prepared.generation_brief_used)
        self.assertTrue(prepared.prompt.startswith(brief + "\n\n"))
        self.assertNotIn(self.task, prepared.prompt)
        self.assertIn("Include the exact task reference DR-624 in the Objet value.", prepared.prompt)
        self.assertEqual(prepared.prompt.splitlines()[-1], baseline.prompt.splitlines()[-1])
        self.assertEqual(prepared.fingerprints, baseline.fingerprints)
        self.assertEqual(prepared.fixed_headers, baseline.fixed_headers)
        self.assertEqual(prepared.draft_sections, baseline.draft_sections)

        self.note.write_text("Référent autorisé : DR-624 contact@example.invalid and other@example.invalid\n")
        ambiguous = self.prepare()
        self.assertFalse(ambiguous.generation_brief_used)
        self.assertTrue(ambiguous.prompt.startswith(self.task + "\n\n"))
        self.assertEqual(ambiguous.draft_headers, ("À", "Objet"))

    def test_bound_recipient_prompt_lists_only_editable_fields_and_names_a_greeting_when_present(self):
        self.declare_recipient_source()
        self.note.write_bytes(self.note.read_bytes() + "Clause approuvée le 4 mai.\r\n".encode())
        self.scope.update(fixed_sections={"validation": {"source": self.note.name, "starts_with": "Clause approuvée"}},
                          max_words=12)
        for first in ("salutation", "greeting", "message"):
            with self.subTest(first=first):
                self.scope["sections"] = [first, "validation", "suivi"]
                prepared = self.prepare()
                format_block = prepared.prompt.split("\n\nEditable draft fields:\n", 1)[1].split("\n", 1)[0]
                schema = json.loads(format_block)
                self.assertEqual(schema["headers"], ["Objet"])
                self.assertEqual(schema["sections"], [first, "suivi"])
                self.assertEqual(schema["fixed_headers"], ["À"])
                self.assertEqual(schema["fixed_sections"], ["validation"])
                self.assertIn("Section values are body text only.", prepared.prompt)
                if first == "message":
                    self.assertNotIn("Write only the greeting", prepared.prompt)
                else:
                    self.assertIn(f"Write only the greeting in {first}.", prepared.prompt)

    def test_bound_recipient_rejects_an_email_header_instead_of_the_first_body_section(self):
        self.declare_recipient_source()
        prepared = self.prepare()
        verify = Mock(return_value={"code": 0})
        for header in ("À: contact@example.invalid", "À: other@example.invalid", "Cc: other@example.invalid",
                       "Bcc: other@example.invalid", "Bcc： other@example.invalid"):
            with self.subTest(header=header):
                reply = self.reply({"Objet": "Suivi DR-624"}, {"salutation": header, "suivi": self.sections[1]})
                with self.assertRaises(draft_plan.DraftPlanRenderError) as rejected:
                    draft_plan.apply_draft_plan(self.workspace, prepared, reply, verify)
                self.assertEqual(rejected.exception.reason, "body_envelope")
                self.assertEqual(self.state(), self.original)
                verify.assert_not_called()

    def test_bound_recipient_rejects_an_email_header_after_a_fixed_greeting(self):
        self.declare_recipient_source()
        self.scope["fixed_sections"] = {"salutation": {"text": "Bonjour,"}}
        prepared = self.prepare()
        self.assertEqual(prepared.fixed_headers, (("À", "contact@example.invalid"),))
        self.assertEqual(prepared.draft_sections, ("suivi",))
        verify = Mock(return_value={"code": 0})
        for header in ("À: contact@example.invalid", "À: other@example.invalid", "Cc: other@example.invalid"):
            with self.subTest(header=header):
                reply = self.reply({"Objet": "Suivi DR-624"}, {"suivi": header})
                with self.assertRaises(draft_plan.DraftPlanRenderError) as rejected:
                    draft_plan.apply_draft_plan(self.workspace, prepared, reply, verify)
                self.assertEqual(rejected.exception.reason, "body_envelope")
                self.assertEqual(self.state(), self.original)
                verify.assert_not_called()

    def test_explicit_recipient_authority_falls_back_when_the_case_line_is_not_unique_and_exact(self):
        self.declare_recipient_source()
        task = self.task
        authority = self.note.read_text()
        cases = (
            (task, authority.replace("Référent", "référent")),
            (task, authority.replace("DR-624", "dr-624")),
            (task, authority.replace("DR-624", "DR-624-ARCHIVE")),
            (task, "Référent autorisé : DR-624@example.invalid\n"),
            (task, authority.rstrip() + " autre@example.invalid\n"),
            (task, authority + authority.replace("contact", "autre")),
            (task + " Puis « Objet: » avec la référence DR-625.", authority),
            ("Rédige un suivi du dossier DR-624.", authority),
        )
        ordinary_scope = {key: value for key, value in self.scope.items() if key != "recipient_source"}
        for candidate_task, source in cases:
            with self.subTest(task=candidate_task, source=source):
                self.task = candidate_task
                self.note.write_text(source)
                prepared = self.prepare()
                ordinary = draft_plan.prepare_draft_plan(self.workspace, ordinary_scope, candidate_task)
                self.assertEqual(prepared.fixed_headers, ())
                self.assertEqual(prepared.draft_headers, ("À", "Objet"))
                self.assertEqual(prepared.prompt, ordinary.prompt)

        draft_plan.apply_draft_plan(self.workspace, prepared, self.reply(), lambda: {"code": 0})
        self.assertTrue(self.draft.read_text().startswith("À: client@example.invalid\n"))

    def test_explicit_recipient_authority_rejects_an_override_and_keeps_source_fingerprint(self):
        self.declare_recipient_source()
        prepared = self.prepare()
        verify = Mock(return_value={"code": 0})
        with self.assertRaises(draft_plan.DraftPlanRenderError) as rejected:
            draft_plan.apply_draft_plan(self.workspace, prepared, self.reply({
                "À": "other@example.invalid", "Objet": "Suivi DR-624",
            }), verify)
        self.assertNotIn("other@example.invalid", str(rejected.exception))
        self.assertEqual(self.state(), self.original)
        verify.assert_not_called()

        self.note.write_text(self.note.read_text().replace("contact@", "new@"))
        with self.assertRaisesRegex(ValueError, "changed since preparation"):
            draft_plan.apply_draft_plan(self.workspace, prepared, self.reply({"Objet": "Suivi DR-624"}), verify)
        self.assertEqual(self.state(), self.original)
        verify.assert_not_called()

    def test_fixed_section_preserves_exact_source_text_and_declared_order(self):
        clause = "  Texte approuvé n° 4.  "
        self.note.write_bytes(("Décision du comité\r\n" + clause + "\r\n").encode())
        self.scope.update(sections=["salutation", "validation", "suivi"], max_words=7,
                          fixed_sections={"validation": {"source": self.note.name, "starts_with": "  Texte approuvé"}})
        prepared = self.prepare()
        self.assertEqual(prepared.sections, ("salutation", "validation", "suivi"))
        self.assertEqual(prepared.draft_sections, ("salutation", "suivi"))
        self.assertEqual(prepared.fixed_sections, (("validation", clause),))
        self.assertEqual(prepared.prompt.count(clause), 1)
        self.assertIn('"draft_sections": ["salutation", "suivi"]', prepared.prompt)
        self.assertIn('"fixed_sections": ["validation"]', prepared.prompt)
        self.assertIn("Use at most 3 words across the editable body sections.", prepared.prompt)

        reply = self.reply(sections={"suivi": " Veuillez répondre. ", "salutation": " Bonjour. "})
        draft_plan.apply_draft_plan(self.workspace, prepared, reply, lambda: {"code": 0})
        self.assertEqual(self.draft.read_text().split("\n\n", 1)[1],
                         "Bonjour.\n\n" + clause + "\n\nVeuillez répondre.\n")
        self.assertEqual(self.note.read_bytes(), ("Décision du comité\r\n" + clause + "\r\n").encode())

    def test_literal_fixed_greeting_is_excluded_from_generation_and_counts_in_the_rendered_body(self):
        self.scope["fixed_sections"] = {"salutation": {"text": "Bonjour,"}}
        prepared = self.prepare()
        self.assertEqual(prepared.fixed_sections, (("salutation", "Bonjour,"),))
        self.assertEqual(prepared.draft_sections, ("suivi",))
        self.assertIn('"draft_sections": ["suivi"]', prepared.prompt)
        self.assertIn("Use at most 3 words across the editable body sections.", prepared.prompt)
        verify = Mock(return_value={"code": 0})
        for sections, reason in (({"salutation": "Bonsoir,", "suivi": "Rendez-vous confirmé jeudi."}, "section_shape"),
                                 ({"suivi": "Rendez-vous confirmé pour jeudi."}, "word_limit")):
            with self.subTest(reason=reason):
                with self.assertRaises(draft_plan.DraftPlanRenderError) as rejected:
                    draft_plan.apply_draft_plan(self.workspace, prepared, self.reply(sections=sections), verify)
                self.assertEqual(rejected.exception.reason, reason)
                self.assertEqual(self.state(), self.original)
                verify.assert_not_called()

        reply = self.reply(sections={"suivi": "Rendez-vous confirmé jeudi."})
        draft_plan.apply_draft_plan(self.workspace, prepared, reply, verify)
        self.assertEqual(self.draft.read_text().split("\n\n", 1)[1], "Bonjour,\n\nRendez-vous confirmé jeudi.\n")
        verify.assert_called_once()

    def test_literal_fixed_section_refuses_multiline_text_and_control_characters(self):
        for formula in ("Bonjour,\nSuite", "Bonjour,\r\nSuite", "Bonjour,\t", "Bonjour,\x00",
                        "Bonjour,\u2028Suite", "Bonjour,\u200b"):
            with self.subTest(formula=formula):
                self.scope["fixed_sections"] = {"salutation": {"text": formula}}
                with self.assertRaises(ValueError):
                    self.prepare()
                self.assertEqual(self.state(), self.original)

    def test_fixed_sections_reject_override_and_require_an_exact_editable_object(self):
        self.scope["fixed_sections"] = {"suivi": {"source": self.note.name, "starts_with": "Référence"}}
        prepared = self.prepare()
        verify = Mock()
        proposals = ({"salutation": "Bonjour", "suivi": "PRIVATE-OVERRIDE"},
                     {"salutation": "Bonjour", "unknown": "PRIVATE-OVERRIDE"},
                     {}, ["Bonjour"])
        for sections in proposals:
            with self.subTest(sections=sections), self.assertRaises(draft_plan.DraftPlanRenderError) as rejected:
                draft_plan.apply_draft_plan(self.workspace, prepared, self.reply(sections=sections), verify)
            self.assertEqual(rejected.exception.reason, "section_shape")
            self.assertNotIn("PRIVATE-OVERRIDE", str(rejected.exception))
            self.assertEqual(self.state(), self.original)
        verify.assert_not_called()

        self.note.write_text("Référence RD-18.\n")
        with self.assertRaisesRegex(ValueError, "changed since preparation"):
            draft_plan.apply_draft_plan(self.workspace, prepared,
                                        self.reply(sections={"salutation": "Bonjour."}), verify)
        self.assertEqual(self.state(), self.original)
        verify.assert_not_called()

    def test_all_fixed_sections_accept_an_empty_object_and_count_in_word_limit(self):
        self.scope["fixed_sections"] = {
            "suivi": {"source": self.note.name, "starts_with": "Référence"},
            "salutation": {"source": self.note.name, "starts_with": "Validation"},
        }
        prepared = self.prepare()
        self.assertEqual(prepared.draft_sections, ())
        self.assertEqual(prepared.fixed_sections, (("salutation", "Validation de l'offre."),
                                                   ("suivi", "Référence RD-17.")))
        verify = Mock(return_value={"code": 0})
        with self.assertRaises(draft_plan.DraftPlanRenderError) as rejected:
            draft_plan.apply_draft_plan(self.workspace, prepared, self.reply(sections={}), verify)
        self.assertEqual(rejected.exception.reason, "word_limit")
        self.assertEqual(self.state(), self.original)
        verify.assert_not_called()

        self.scope["max_words"] = 5
        draft_plan.apply_draft_plan(self.workspace, self.prepare(), self.reply(sections={}), verify)
        self.assertTrue(self.draft.read_text().endswith("Validation de l'offre.\n\nRéférence RD-17.\n"))
        verify.assert_called_once()

    def test_fixed_section_requires_a_declared_safe_selector_and_one_bounded_line(self):
        selector = {"source": self.note.name, "starts_with": "Vérifié"}
        invalid = (None, [], {"Objet": selector}, {"salutation": "Vérifié"},
                   *({"suivi": selector | changes} for changes in (
                       {"source": self.draft.name}, {"source": "./direction.md"}, {"source": []},
                       {"starts_with": ""}, {"starts_with": "   "}, {"starts_with": "é" * 121},
                       {"starts_with": "Vérifié\u2028"}, {"starts_with": "Vérifié\u200b"}, {"other": True},
                   )))
        for selectors in invalid:
            with self.subTest(selectors=selectors), self.assertRaises(ValueError):
                draft_plan.parse_draft_plan_scope(json.dumps(self.scope | {"fixed_sections": selectors}))

        self.scope["fixed_sections"] = {"suivi": selector}
        for contents, error in (("non Vérifié", "exactly one"), ("vérifié", "exactly one"),
                                ("Vérifié\nVérifié", "exactly one"),
                                ("Vérifié\u2028caché", "without controls"),
                                ("Vérifié\rcaché", "without controls"),
                                ("Vérifié\ttexte", "without controls"),
                                ("Vérifié " + "é" * 512, "bounded source line")):
            self.note.write_text(contents)
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.prepare()
        clause = "é" * 512
        self.note.write_text(clause + "\n")
        self.scope["fixed_sections"]["suivi"]["starts_with"] = "é" * 120
        self.assertEqual(self.prepare().fixed_sections, (("suivi", clause),))
        self.assertEqual(self.state(), self.original)

    def test_csv_projection_uses_one_exact_row_and_keeps_the_section_local(self):
        table = self.declare_csv_projection()
        original_table = table.read_bytes()
        prepared = self.prepare()
        expected = "Option le 2032-02-29 de 09:30 à 10:00 (Salle, côté cour)."
        self.assertEqual(prepared.fixed_sections, (("suivi", expected),))
        self.assertEqual(prepared.draft_sections, ("salutation",))
        self.assertNotIn(expected, prepared.prompt)
        self.assertEqual(json.loads(prepared.prompt.splitlines()[-1])[table.name].encode(), original_table)
        self.assertIn("Use at most 5 words across the editable body sections.", prepared.prompt)

        verify = Mock(return_value={"code": 0})
        for sections, reason in (({"salutation": "Bonjour", "suivi": "Une autre option"}, "section_shape"),
                                 ({"salutation": "Un texte de six mots seulement"}, "word_limit")):
            with self.subTest(reason=reason), self.assertRaises(draft_plan.DraftPlanRenderError) as rejected:
                draft_plan.apply_draft_plan(self.workspace, prepared, self.reply(sections=sections), verify)
            self.assertEqual(rejected.exception.reason, reason)
            verify.assert_not_called()
            self.assertEqual(self.state(), self.original)

        reply = self.reply(sections={"salutation": "Bonjour,"})
        draft_plan.apply_draft_plan(self.workspace, prepared, reply, verify)
        self.assertTrue(self.draft.read_text().endswith("Bonjour,\n\n" + expected + "\n"))
        self.assertTrue(draft_plan.fixed_draft_matches(self.workspace, prepared))
        self.assertEqual(table.read_bytes(), original_table)
        verify.assert_called_once()
        self.draft.write_text(self.draft.read_text().replace("09:30", "09:31"))
        self.assertFalse(draft_plan.fixed_draft_matches(self.workspace, prepared))

    def test_csv_projection_refuses_source_changes_before_writing(self):
        table = self.declare_csv_projection()
        prepared = self.prepare()
        table.write_bytes(table.read_bytes().replace(b"09:30", b"09:31"))
        verify = Mock(return_value={"code": 0})
        with self.assertRaisesRegex(ValueError, "changed since preparation"):
            draft_plan.apply_draft_plan(self.workspace, prepared, self.reply(sections={"salutation": "Bonjour,"}),
                                        verify)
        verify.assert_not_called()
        self.assertEqual(self.state(), self.original)

    def test_csv_projection_can_read_declared_semicolon_with_comma_in_text(self):
        table = self.declare_csv_projection()
        table.write_text('case;state;day;start;end;room\n'
                         'RD-17;active;2032-02-29;09:30;10:00;"Salle; côté cour, porte B"\n')
        self.scope['fixed_sections']['suivi']['delimiter'] = ';'
        self.assertEqual(self.prepare().fixed_sections,
                         (('suivi', 'Option le 2032-02-29 de 09:30 à 10:00 (Salle; côté cour, porte B).'),))

    def test_csv_projection_validates_the_operator_selector(self):
        table = self.declare_csv_projection()
        selector = self.scope["fixed_sections"]["suivi"]
        candidates = (
            {"source": self.note.name}, {"source": "unknown.csv"}, {"where": {}},
            {"where": {"case": 17}}, {"where": {"case": "x\ny"}}, {"columns": {"day": "datetime"}},
            {"delimiter": "\t"},
            {"template": ""}, {"template": "a\nb"}, {"template": "é" * 257}, {"template": "{day"},
            {"template": "{day.real} {start} {end} {room}"},
            {"template": "{day[0]} {start} {end} {room}"},
            {"template": "{day!r} {start} {end} {room}"},
            {"template": "{day:10} {start} {end} {room}"},
            {"template": "{day} {start} {end} {other}"},
            {"template": "{day} {start} {end} {room} {room}"},
        )
        self.assertEqual(selector["source"], table.name)
        for changes in candidates:
            self.scope["fixed_sections"]["suivi"] = selector | changes
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.prepare()

    def test_csv_projection_rejects_ambiguous_malformed_or_unsafe_source_values(self):
        table = self.declare_csv_projection()
        baseline = table.read_text()
        selected = baseline.splitlines()[-1]
        candidates = (
            (baseline + selected + "\n", "exactly one"),
            (baseline + selected.replace("09:30", "09:45") + "\n", "exactly one"),
            (baseline.replace("RD-17,active", "RD-17,ACTIVE"), "exactly one"),
            (baseline.replace("RD-17,active", "RD-17,cancelled"), "exactly one"),
            (baseline.replace("day,start", "day,day"), "distinct"),
            (baseline.replace("day,start", "day,open"), "column missing"),
            (baseline + "four,columns,on,purpose\n", "header width"),
            (baseline.replace("2032-02-29", "2031-02-29"), "YYYY-MM-DD or HH:MM"),
            (baseline.replace("2032-02-29", "20320229"), "YYYY-MM-DD or HH:MM"),
            (baseline.replace("09:30", "9:30"), "YYYY-MM-DD or HH:MM"),
            (baseline.replace("09:30", "24:00"), "YYYY-MM-DD or HH:MM"),
            (baseline.replace("09:30", "09:30+02:00"), "YYYY-MM-DD or HH:MM"),
            (baseline.replace("Salle, côté cour", "Salle\ncour"), "nonempty single-line"),
            (baseline.replace("Salle, côté cour", "Salle\u200bcour"), "nonempty single-line"),
            (baseline.replace("Salle, côté cour", "é" * 121), "nonempty single-line"),
        )
        for index, (text, error) in enumerate(candidates):
            table.write_text(text)
            with self.subTest(case=index), self.assertRaisesRegex(ValueError, error):
                self.prepare()
            self.assertEqual(self.state(), self.original)
        table.write_text(baseline.replace("Salle, côté cour", "Cc: copy@example.invalid"))
        self.scope["fixed_sections"]["suivi"]["template"] = "{room} {day} {start} {end}"
        with self.assertRaisesRegex(ValueError, "without an email header"):
            self.prepare()

    def test_empty_section_reports_only_its_declared_label(self):
        prepared = self.prepare()
        reply = self.reply(sections=[" ", "PRIVATE-REPLY"])
        verify = Mock()
        with self.assertRaises(draft_plan.DraftPlanFormatError) as rejected:
            draft_plan.apply_draft_plan(self.workspace, prepared, reply, verify)
        self.assertIn("salutation", rejected.exception.hint)
        self.assertNotIn("PRIVATE-REPLY", rejected.exception.hint)
        self.assertEqual(self.state(), self.original)
        verify.assert_not_called()

    def test_malformed_replies_do_not_write_or_disclose_their_content(self):
        marker = "PRIVATE-REPLY-341"
        replies = (
            self.reply(["client@example.invalid\r\nBcc: " + marker, self.headers[1]]),
            self.reply(["client@example.invalid", "Objet： " + marker]),
            self.reply(["", self.headers[1]]),
            self.reply(["subject alone"]),
            self.reply(sections=["  Bcc： " + marker, "Bonjour"]),
            self.reply(sections=["Bonjour", marker + "\u2028Bye"]),
            self.reply(sections=["Bonjour", marker + " two three four"]),
            self.reply(sections=["Bonjour", {marker: "text"}]),
            self.reply(sections=[]),
            self.reply(sections={"salutation": "Bonjour", marker: "Ne pas transmettre"}),
            self.reply(sections=["Bonjour", "a" * 12_001]),
            '{"headers":[],"sections":[],"' + marker + '":"unexpected"}',
            '{"headers":[],"headers":[],"sections":["' + marker + '"]}',
            marker * 2000,
        )
        prepared = self.prepare()
        verify = Mock()
        for reply in replies:
            with self.subTest(length=len(reply)), self.assertRaises(ValueError) as rejected:
                draft_plan.apply_draft_plan(self.workspace, prepared, reply, verify)
            self.assertNotIn(marker, str(rejected.exception))
            self.assertEqual(self.state(), self.original)
        verify.assert_not_called()

    def test_oracle_diagnostic_is_separate_redacted_and_bounded_after_rollback(self):
        prepared = self.prepare()
        fake_secret = "FAKE" * 8

        def verify():
            self.assertNotEqual(self.state(), self.original)
            return {"code": 1, "output": f"{self.root}/client.txt: Missing date. Bearer {fake_secret}\n" + "x" * 1000}

        with self.assertRaises(draft_plan.DraftPlanOracleRejected) as rejected:
            draft_plan.apply_draft_plan(self.workspace, prepared, self.reply(), verify)
        self.assertEqual(self.state(), self.original)
        error = rejected.exception
        self.assertIn("Missing date", error.diagnostic)
        self.assertIn("[redacted]", error.diagnostic)
        self.assertNotIn(str(self.root), error.diagnostic)
        self.assertNotIn(fake_secret, error.diagnostic)
        self.assertNotIn("Missing date", str(error))
        self.assertLessEqual(len(error.diagnostic.encode()), 600)

    def test_local_draft_diagnostic_keeps_assertion_after_a_long_traceback(self):
        traceback = ("Traceback (most recent call last):\n" + "    script traceback details\n" * 50
                     + "AssertionError: The draft omits the outcome when nobody replies.\n")
        diagnostic = draft_plan._diagnostic({"code": 1, "output": traceback}, self.root)
        self.assertEqual(diagnostic, "AssertionError: The draft omits the outcome when nobody replies.")

    def test_operator_oracle_messages_are_exact_and_hidden(self):
        message = "Créneau refusé par le contrôle interne"
        self.scope["oracle_assertions"] = {message: "schedule"}
        prepared = self.prepare()
        self.assertNotIn(message, prepared.prompt)

        for outcome, reason in (
            ({"output": f"Traceback details\nAssertionError: {message}"}, "schedule"),
            ({"output": message}, "recheck"),
            ({"output": f"AssertionError: {message} suffix"}, "recheck"),
            ({"output": f"AssertionError: {message} \n"}, "recheck"),
            ({"output": f"AssertionError: {message}\nSubsequent error"}, "recheck"),
            ({"output": f"AssertionError: {message}", "timed_out": True}, None),
            ({"output": f"AssertionError: {message}", "code": 2}, None),
            ({"output": "AssertionError: GAMMA_DRAFT_REJECT: recipient"}, "recipient"),
        ):
            with self.subTest(outcome=outcome):
                with self.assertRaises(draft_plan.DraftPlanOracleRejected) as rejected:
                    draft_plan.apply_draft_plan(self.workspace, prepared, self.reply(), lambda: {"code": 1, **outcome})
                self.assertEqual(rejected.exception.retry_reason, reason)
                self.assertEqual(rejected.exception.diagnostic, "")
                self.assertEqual(self.state(), self.original)

    def test_operator_oracle_messages_reject_unbounded_or_unknown_entries(self):
        for assertions in ({}, {"Bad\nline": "schedule"}, {"é" * 121: "schedule"}, {"Bad date": "private"},
                           {"Bad date": []}, {f"Message {number}": "schedule" for number in range(17)}):
            with self.subTest(assertions=assertions):
                self.scope["oracle_assertions"] = assertions
                with self.assertRaises(ValueError):
                    self.prepare()

    def test_scope_and_sources_reject_unsafe_paths_redaction_and_limits(self):
        scopes = (
            {"inputs": [self.draft.name]}, {"inputs": ["tests/file.md"]}, {"inputs": ["./direction.md"]},
            {"headers": ["To", "TO"]}, {"headers": ["Sujet: Extra"]}, {"sections": ["   "]},
            {"max_words": True}, {"max_words": None}, {"draft": "../other.txt"}, {"draft": "secret.txt"},
        )
        for changes in scopes:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                draft_plan.parse_draft_plan_scope(json.dumps(self.scope | changes))
        self.scope["inputs"] = ["alias.md"]
        alias = self.root / "alias.md"
        alias.symlink_to(self.note)
        with self.assertRaises(ValueError):
            self.prepare()
        alias.unlink()
        os.link(self.note, alias)
        with self.assertRaises(ValueError):
            self.prepare()
        alias.unlink()
        self.scope["inputs"] = [self.note.name, self.mail.name]
        self.note.write_bytes(b"a" * 13_000)
        self.mail.write_bytes(b"b" * 13_000)
        with self.assertRaisesRegex(ValueError, "aggregate"):
            self.prepare()
        self.note.write_text("Bearer " + "FAKE" * 8)
        with self.assertRaisesRegex(ValueError, "redacted"):
            self.prepare()
        self.note.write_bytes(b"\xff")
        with self.assertRaisesRegex(ValueError, "UTF-8"):
            self.prepare()
        self.assertEqual(self.state(), self.original)

    def test_stale_source_or_stale_draft_is_rejected_prewrite(self):
        verify = Mock()
        prepared = self.prepare()
        self.note.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "changed since preparation"):
            draft_plan.apply_draft_plan(self.workspace, prepared, self.reply(), verify)
        self.assertEqual(self.state(), self.original)
        prepared = self.prepare()
        external = b"A later draft\n"
        self.draft.write_bytes(external)
        with self.assertRaisesRegex(ValueError, "changed since preparation"):
            draft_plan.apply_draft_plan(self.workspace, prepared, self.reply(), verify)
        self.assertEqual(self.draft.read_bytes(), external)
        verify.assert_not_called()

    def test_green_oracle_with_changed_source_restores_only_the_draft(self):
        prepared = self.prepare()
        external = b"An edited source\n"

        def verify():
            self.note.write_bytes(external)
            return {"code": 0}

        with self.assertRaisesRegex(ValueError, "changed during"):
            draft_plan.apply_draft_plan(self.workspace, prepared, self.reply(), verify)
        self.assertEqual(self.state(), self.original)
        self.assertEqual(self.note.read_bytes(), external)

    def test_external_draft_edit_is_preserved_when_verifying(self):
        for code in (0, 1):
            with self.subTest(code=code):
                prepared = self.prepare()
                external = f"A newer draft {code}\n".encode()

                def verify():
                    self.draft.write_bytes(external)
                    self.draft.chmod(0o600)
                    return {"code": code}

                with self.assertRaises(draft_plan.DraftPlanRollbackFailed):
                    draft_plan.apply_draft_plan(self.workspace, prepared, self.reply(), verify)
                self.assertEqual(self.draft.read_bytes(), external)
                self.assertEqual(self.draft.stat().st_mode & 0o777, 0o600)

    def test_initial_write_failure_does_not_run_the_oracle(self):
        prepared = self.prepare()
        verify = Mock()
        with patch.object(draft_plan, "_replace", side_effect=OSError), self.assertRaises(OSError):
            draft_plan.apply_draft_plan(self.workspace, prepared, self.reply(), verify)
        self.assertEqual(self.state(), self.original)
        verify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
