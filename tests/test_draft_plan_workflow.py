import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

from mygalia.cocoon import CocoonRedactor, resolve_cocoon
from mygalia.draft_plan import _oracle_retry_reason, parse_draft_plan_scope, prepare_draft_plan
from mygalia.harness import (DRAFT_FINAL_REVIEW_SYSTEM, DRAFT_PLAN_SYSTEM, Harness, ReviewFinding, Verification,
                                  draft_retry_request, draft_review_prompt, review_retracts)
from mygalia.models import Usage
from mygalia.sandbox import CommandResult
from mygalia.workers import WorkerReport
from mygalia.workspace import Workspace


_ADDRESS = "team@example.org"
_DIAGNOSTIC = "Use the date for the selected slot. Private oracle detail: diagnostic@private.example"
_LOCAL_DRAFT_SENTINEL = "local-worker-draft-only"
_SCOPE = parse_draft_plan_scope(json.dumps({
    "inputs": ["policy.md", "schedule.txt"], "draft": "draft.txt",
    "headers": ["À", "Objet"], "sections": ["opening", "schedule"], "max_words": 30,
}))


def draft_reply(date="2028-04-15", address=_ADDRESS):
    return json.dumps({"headers": [address, "Rendez-vous"], "sections": ["Bonjour.", f"Date {date}."]},
                      ensure_ascii=False)


class FixtureOracle:
    def run(self, root, *_args, **_kwargs):
        body = (root / "draft.txt").read_text()
        valid = body == f"À: {_ADDRESS}\nObjet: Rendez-vous\n\nBonjour.\n\nDate 2028-04-15.\n"
        return CommandResult(int(not valid), "Verified" if valid else _DIAGNOSTIC)


class FixtureWorkers:
    context, timeout, steps, model = 8192, 60, 2, "base"

    def __init__(self, respond):
        self.respond = respond
        self.drafts, self.workers = [], []

    def run(self, kind, *_args, **_kwargs):
        self.workers.append(kind)
        return WorkerReport(kind, 0, {"files": ["policy.md"]} if kind == "spider" else {}, Usage())

    def draft_chat(self, system, prompt, schema, *, usage, **_kwargs):
        self.drafts.append(prompt)
        usage.calls += 1
        usage.input += 365
        usage.output += 69
        return self.respond(len(self.drafts))


class FixtureFrontier:
    input_bytes = 8000

    def __init__(self, respond):
        self.respond, self.usage = respond, Usage()
        self.calls = []

    def call(self, system, prompt, *, phase, **options):
        self.calls.append((phase, prompt, options))
        self.usage.calls += 1
        return self.respond(phase, prompt)


class DraftPlanWorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / "policy.md").write_text(f"Contact: {_ADDRESS}\nPrepare an unsent draft.")
        (self.root / "schedule.txt").write_text("The approved date is 2028-04-15.\n")
        (self.root / "draft.txt").write_text("OLD UNTRUSTED DRAFT\n")

    def test_local_repair_precedes_a_single_complete_review(self):
        workers = FixtureWorkers(lambda attempt: draft_reply("2028-04-14" if attempt == 1 else "2028-04-15"))
        frontier = FixtureFrontier(lambda _phase, _prompt: '{"action":"finish"}')
        harness = Harness(FixtureOracle(), frontier, workers, max_calls=4, profile="enterprise",
                          strategy="auto", draft_plan=_SCOPE)
        report = harness.run(self.root, "Draft a confirmation email.", Verification(("check",)))

        self.assertEqual((report.status, report.settings["draft_plan"]), ("verified", "local_verified"))
        self.assertEqual(report.settings["route"]["source"], "local")
        self.assertEqual(report.settings["route"]["mode"], "econome")
        self.assertEqual(workers.workers, ["spider"])
        self.assertNotIn("OLD UNTRUSTED DRAFT", workers.drafts[0])
        self.assertIn("Use the date for the selected slot", workers.drafts[1])
        self.assertEqual(report.workers[-1]["usage"]["tokens"], 868)
        phase, prompt, kwargs = frontier.calls[0]
        self.assertEqual(phase, "review")
        self.assertTrue(kwargs["light_review"])
        self.assertEqual(len(frontier.calls), 1)
        payload = json.loads(prompt)
        self.assertEqual(payload["draft"], "draft.txt\n" + (self.root / "draft.txt").read_text())
        self.assertEqual(payload["sources"], [
            name + "\n" + (self.root / name).read_text() for name in ("policy.md", "schedule.txt")
        ])
        self.assertNotIn("diagnostic@private.example", prompt)

    def test_mapped_oracle_rejection_steers_local_retry_without_its_text(self):
        original = (self.root / "draft.txt").read_bytes()
        assertion = "Private checker refused the selected slot"
        scope = _SCOPE | {"oracle_assertions": {assertion: "schedule"}}

        class ScheduleOracle(FixtureOracle):
            def run(self, root, *args, **kwargs):
                result = super().run(root, *args, **kwargs)
                if result.code and (root / "draft.txt").read_bytes() != original:
                    return CommandResult(1, f"{_DIAGNOSTIC}\nAssertionError: {assertion}")
                return result

        def respond(attempt):
            self.assertEqual((self.root / "draft.txt").read_bytes(), original)
            return draft_reply("2028-04-14" if attempt == 1 else "2028-04-15")

        workers = FixtureWorkers(respond)
        frontier = FixtureFrontier(lambda _phase, _prompt: '{"action":"finish"}')
        harness = Harness(ScheduleOracle(), frontier, workers, max_calls=4, profile="enterprise",
                          strategy="auto", cocoon="full", draft_plan=scope)
        report = harness.run(self.root, "Draft a confirmation email.", Verification(("check",)))

        self.assertEqual((report.status, report.settings["draft_plan"]), ("verified", "local_verified"))
        self.assertEqual(report.workers[-1]["draft_oracle_reasons"], ["schedule"])
        self.assertEqual([phase for phase, *_ in frontier.calls], ["review"])
        self.assertEqual(len(workers.drafts), 2)
        self.assertIn("Recheck the applicable dates, times and deadlines", workers.drafts[1])
        self.assertNotIn("2028-04-14", workers.drafts[1])
        all_prompts = "\n".join(workers.drafts + [prompt for _, prompt, _ in frontier.calls])
        self.assertNotIn(assertion, all_prompts)
        self.assertNotIn(_DIAGNOSTIC, all_prompts)

    def test_complete_review_rejects_a_source_changed_after_verification(self):
        workspace = Workspace(self.root)
        task = "Draft a confirmation email."
        prepared = prepare_draft_plan(workspace, _SCOPE, task)
        checked = workspace.snapshot()
        self.assertIsNotNone(draft_review_prompt(workspace, task, prepared, 4000, 3, None, checked))
        (self.root / "schedule.txt").write_text("The approved date is 2028-04-16.\n")
        self.assertIsNone(draft_review_prompt(workspace, task, prepared, 4000, 3, None, checked))

    def test_header_match_receipt_is_exact_optional_and_masked_with_the_draft(self):
        workspace = Workspace(self.root)
        task = f"Commence par `À:` avec {_ADDRESS}, puis « Objet: » avec la référence DR-624."
        prepared = prepare_draft_plan(workspace, _SCOPE, task)
        draft = self.root / "draft.txt"

        def packet(available=4000, **kwargs):
            return draft_review_prompt(workspace, task, prepared, available, 3, masker, workspace.snapshot(), **kwargs)

        masker = CocoonRedactor()
        draft.write_text(f"À: {_ADDRESS}\nObjet: Dossier DR-624\n\nBonjour.\n")
        baseline = packet(include_header_matches=False)
        result = json.loads(packet())
        self.assertEqual(result.pop("exact_header_matches"), [{
            "header": "Objet", "literal": "DR-624", "task_excerpt": "Objet: » avec la référence DR-624",
        }])
        self.assertEqual(result, json.loads(baseline))
        masked_baseline = json.dumps(masker.mask(result), ensure_ascii=False, separators=(",", ":"))
        self.assertNotIn(_ADDRESS, masked_baseline)
        self.assertEqual(packet(len(masked_baseline.encode())), baseline)

        for subject in ("DR-624-ALT", "DR-624.old", "Autre dossier"):
            with self.subTest(subject=subject):
                draft.write_text(f"À: {_ADDRESS}\nObjet: {subject}\n\nLe dossier DR-624 est cité ici.\n")
                self.assertNotIn("exact_header_matches", json.loads(packet()))

    def test_complete_review_can_stop_with_a_verifier_pass(self):
        workers = FixtureWorkers(lambda _attempt: draft_reply())
        frontier = FixtureFrontier(lambda _phase, _prompt: '{"action":"stop","summary":"Review blocked."}')
        harness = Harness(FixtureOracle(), frontier, workers, max_calls=4, profile="enterprise", draft_plan=_SCOPE)
        report = harness.run(self.root, "Draft a confirmation email.", Verification(("check",)))
        self.assertEqual((report.status, report.verification["code"]), ("stopped", 0))
        self.assertEqual(report.summary, "Review blocked.")
        self.assertEqual(len(frontier.calls), 1)
        self.assertEqual(FixtureOracle().run(self.root).code, 0)

    def test_draft_reconsideration_preserves_the_full_review_evidence(self):
        workers = FixtureWorkers(lambda _attempt: self.fail("Worker generation is disabled"))
        packets = {}
        quote = "Date 2028-04-15."

        def respond(phase, prompt):
            if phase == "draft_plan":
                return draft_reply()
            packets[phase] = json.loads(prompt)
            if phase == "review":
                return json.dumps({"action": "repair", "summary": "The stated date is wrong.",
                                   "path": "draft.txt", "quote": quote})
            return json.dumps({"action": "retract", "summary": "The schedule confirms this date.",
                               "path": "draft.txt", "quote": quote})

        frontier = FixtureFrontier(respond)
        report = Harness(FixtureOracle(), frontier, workers, max_calls=4, profile="enterprise",
                         worker_policy="none", draft_plan=_SCOPE).run(
            self.root, "Draft a confirmation email.", Verification(("check",)),
        )
        self.assertEqual((report.status, report.verification["code"]), ("verified", 0))
        self.assertTrue(report.frontier_phases[-1]["complete_draft_reconsideration"])
        self.assertEqual([phase for phase, _, _ in frontier.calls], ["draft_plan", "review", "reconsider"])
        for field in ("task", "draft", "sources"):
            self.assertEqual(packets["reconsider"][field], packets["review"][field])
        self.assertEqual(packets["reconsider"]["finding_quote"], quote)

    def test_reconsideration_resolves_an_exact_finding_reference_after_cocoon(self):
        def respond(phase, prompt):
            if phase == "draft_plan":
                return draft_reply()
            packet = json.loads(prompt)
            if phase == "review":
                quote = packet["draft"].splitlines()[1]
                self.assertIn("__COCOON_", quote)
                return json.dumps({"action": "repair", "summary": "The recipient needs confirmation.",
                                   "path": "draft.txt", "quote": quote})
            self.assertIn(packet["finding_quote"], packet["draft"])
            return json.dumps({"action": "retract", "summary": "The stated recipient matches the contact source.",
                               "path": "draft.txt", "quote_ref": "finding_quote"})

        frontier = FixtureFrontier(respond)
        report = Harness(FixtureOracle(), frontier, FixtureWorkers(lambda _attempt: self.fail("Worker disabled")),
                         max_calls=4, profile="enterprise", worker_policy="none", draft_plan=_SCOPE,
                         cocoon="full").run(self.root, "Draft a confirmation email.", Verification(("check",)))
        self.assertEqual((report.status, report.verification["code"]), ("verified", 0))
        self.assertEqual(report.frontier_phases[-1]["retract_proof"], "finding_quote")
        self.assertEqual(frontier.calls[-1][2]["format_schema"]["properties"]["quote_ref"]["const"], "finding_quote")

    def test_finding_reference_requires_a_single_visible_proof_in_the_draft(self):
        workspace = Workspace(self.root)
        text = "Bonjour Mme Arielle Exemplaire.\n"
        (self.root / "draft.txt").write_text(text)
        finding = ReviewFinding("Check the form of address.", "draft.txt", "Arielle Exemplaire")
        packet = {"finding_to_reconsider": finding.summary, "finding_path": finding.path,
                  "finding_quote": finding.quote, "draft": finding.path + "\n" + text}
        wire = CocoonRedactor().mask(packet)
        self.assertNotEqual(wire["finding_quote"], finding.quote)
        action = {"action": "retract", "summary": "The recipient agrees with the source.",
                  "path": finding.path, "quote_ref": "finding_quote"}

        self.assertTrue(review_retracts(workspace, action, finding, json.dumps(packet), [finding.path], (), draft_wire=wire))
        for result, sent in ((action, None), (action, {**wire, "finding_quote": "Exemplaire"}),
                             ({**action, "path": "policy.md"}, wire), ({**action, "quote": finding.quote}, wire),
                             ({**action, "confirm_deleted": False}, wire), ({**action, "summary": ""}, wire)):
            with self.subTest(result=result, sent=sent):
                self.assertFalse(review_retracts(workspace, result, finding, json.dumps(packet), [finding.path], (),
                                                 draft_wire=sent))

    def test_finding_reference_does_not_close_a_draft_after_source_change(self):
        reviews = []

        def respond(phase, _prompt):
            if phase == "draft_plan":
                return draft_reply()
            if phase == "review" and not reviews:
                reviews.append(phase)
                return '{"action":"repair","summary":"Review date.","path":"draft.txt","quote":"Date 2028-04-15."}'
            if phase == "reconsider":
                (self.root / "schedule.txt").write_text("The approved date changed.\n")
                return '{"action":"retract","summary":"Confirm the date.","path":"draft.txt","quote_ref":"finding_quote"}'
            return '{"action":"stop","summary":"Review the revised source."}'

        frontier = FixtureFrontier(respond)
        report = Harness(FixtureOracle(), frontier, FixtureWorkers(lambda _attempt: self.fail("Worker disabled")),
                         max_calls=4, profile="enterprise", worker_policy="none", draft_plan=_SCOPE).run(
            self.root, "Draft a confirmation email.", Verification(("check",)),
        )
        self.assertIn("stale_verification", report.events)
        self.assertNotEqual(report.status, "verified")
        self.assertFalse(any("retract_proof" in phase for phase in report.frontier_phases))

    def test_worker_none_keeps_supervised_typed_drafting_and_review(self):
        workers = FixtureWorkers(lambda _attempt: self.fail("Worker generation is disabled"))
        frontier = FixtureFrontier(lambda phase, _prompt: draft_reply() if phase == "draft_plan" else '{"action":"finish"}')
        frontier.provider, frontier.model = "anthropic", "claude-haiku-5-5"
        report = Harness(FixtureOracle(), frontier, workers, max_calls=4, profile="enterprise", strategy="vorace",
                         worker_policy="none", draft_plan=_SCOPE).run(
            self.root, "Draft a confirmation email.", Verification(("check",)),
        )
        self.assertEqual((report.status, report.settings["draft_plan"]), ("verified", "frontier_verified"))
        self.assertEqual(workers.workers, ["spider"])
        self.assertEqual(workers.drafts, [])
        self.assertEqual([phase for phase, _, _ in frontier.calls], ["draft_plan", "draft_review"])
        self.assertEqual([options["light_review"] for _, _, options in frontier.calls], [True, True])
        self.assertEqual([options["output_tokens"] for _, _, options in frontier.calls], [850, 768])
        self.assertEqual(report.frontier_phases[1]["draft_review_output_cap"], 768)

    def test_last_call_receives_complete_first_draft_review_and_cannot_inspect(self):
        task = "Draft a confirmation email from both supplied sources."
        sources = [name + "\n" + (self.root / name).read_text() for name in _SCOPE["inputs"]]
        draft = f"À: {_ADDRESS}\nObjet: Rendez-vous\n\nBonjour.\n\nDate 2028-04-15.\n"
        verdicts = ({"action": "finish"},
                    {"action": "inspect", "items": [{"kind": "read", "path": "schedule.txt"}]})

        for verdict in verdicts:
            with self.subTest(verdict=verdict["action"]):
                (self.root / "draft.txt").write_text("OLD UNTRUSTED DRAFT\n")
                reviews = []

                def respond(phase, _prompt):
                    if phase == "draft_plan":
                        return draft_reply("2028-04-14" if len(frontier.calls) == 1 else "2028-04-15")
                    return json.dumps(verdict)

                class RecordingFrontier(FixtureFrontier):
                    def call(self, system, prompt, *, phase, **options):
                        if phase == "final_review":
                            reviews.append((system, prompt, options))
                        return super().call(system, prompt, phase=phase, **options)

                frontier = RecordingFrontier(respond)
                frontier.provider, frontier.model = "anthropic", "claude-haiku-5-5"
                oracle = FixtureOracle()
                verifier = Verification(("check",))
                report = Harness(oracle, frontier, FixtureWorkers(lambda _attempt: self.fail("Worker disabled")),
                                 max_calls=3, profile="enterprise", strategy="auto", worker_policy="none",
                                 draft_plan=_SCOPE, cocoon="false").run(self.root, task, verifier)

                self.assertEqual([phase for phase, _, _ in frontier.calls], ["draft_plan", "draft_plan", "final_review"])
                self.assertEqual([phase["action"] for phase in report.frontier_phases[:2]],
                                 ["oracle_rejected", "verified"])
                final = report.frontier_phases[-1]
                self.assertEqual((final["phase"], final["request_phase"], final["check"]),
                                 ("review", "final_review", "PASS"))
                self.assertTrue(final["complete_draft_review"])
                system, prompt, options = reviews[0]
                for action in ("finish", "repair", "stop"):
                    self.assertIn(action, system)
                self.assertNotIn("Inspect if evidence is missing", system)
                self.assertEqual(options["input_bytes"], 4000)
                self.assertLessEqual(len((system + prompt).encode("utf-8")), options["input_bytes"])
                self.assertLessEqual(options["output_tokens"], 768)
                self.assertTrue(options["light_review"])
                self.assertEqual(json.loads(prompt), {"task": task, "draft": "draft.txt\n" + draft,
                                                      "sources": sources, "calls_left": 1})
                self.assertEqual(verifier.run(oracle, self.root).code, 0)
                self.assertEqual(report.verification["code"], 0)
                if verdict["action"] == "finish":
                    self.assertEqual((final["action"], report.status), ("finish", "verified"))
                else:
                    self.assertEqual(final["action"], "invalid_response")
                    self.assertNotEqual(report.status, "verified")

    def test_mutant_style_reaches_local_draft_and_local_retry(self):
        guidance = "Compare dates against the current policy before drafting."
        workers = FixtureWorkers(lambda _attempt: draft_reply("2028-04-14"))

        def respond(phase, prompt):
            self.assertNotIn(guidance, prompt)
            return draft_reply() if phase == "draft_plan" else '{"action":"finish"}'

        frontier = FixtureFrontier(respond)
        with TemporaryDirectory() as state:
            path = Path(state) / "style.json"
            path.write_text(json.dumps({"version": 1, "style": guidance}))
            report = Harness(FixtureOracle(), frontier, workers, max_calls=4, profile="enterprise",
                             mutant=True, style_file=path, draft_plan=_SCOPE).run(
                self.root, "Draft a confirmation email.", Verification(("check",)),
            )
        self.assertEqual((report.status, report.settings["draft_plan"]), ("verified", "frontier_verified"))
        self.assertEqual(len(workers.drafts), 2)
        self.assertTrue(all(guidance in draft for draft in workers.drafts))

    def test_local_format_retry_receives_the_word_limit_failure_without_the_bad_body(self):
        long_body = "bad-draft-only " * 32
        malformed = json.loads(draft_reply())
        malformed["sections"][0] = long_body
        workers = FixtureWorkers(lambda attempt: json.dumps(malformed) if attempt == 1 else draft_reply())
        frontier = FixtureFrontier(lambda _phase, _prompt: '{"action":"finish"}')
        harness = Harness(FixtureOracle(), frontier, workers, max_calls=3, profile="enterprise", draft_plan=_SCOPE)
        report = harness.run(self.root, "Draft a confirmation email.", Verification(("check",)))

        self.assertEqual(report.status, "verified")
        self.assertEqual(report.workers[-1]["draft_format_reasons"], ["word_limit"])
        self.assertIn("Draft body exceeds its word limit", workers.drafts[1])
        self.assertNotIn("bad-draft-only", workers.drafts[1])
        self.assertEqual(len(frontier.calls), 1)

    def test_fixed_clause_is_absent_from_the_generation_schema_and_present_in_verified_draft(self):
        source = "Date 2028-04-15."
        (self.root / "schedule.txt").write_text(source + "\n")
        scope = _SCOPE | {"fixed_sections": {"schedule": {"source": "schedule.txt", "starts_with": "Date "}}}
        generated = json.dumps({"headers": {"À": _ADDRESS, "Objet": "Rendez-vous"},
                                "sections": {"opening": "Bonjour."}}, ensure_ascii=False)
        schemas = []

        class RecordedWorker(FixtureWorkers):
            def draft_chat(self, system, prompt, schema, *, usage, **options):
                schemas.append(schema)
                return super().draft_chat(system, prompt, schema, usage=usage, **options)

        workers = RecordedWorker(lambda _attempt: generated)
        frontier = FixtureFrontier(lambda _phase, _prompt: '{"action":"finish"}')
        harness = Harness(FixtureOracle(), frontier, workers, max_calls=1, profile="enterprise",
                          vorace=True, cocoon="full", draft_plan=scope)
        report = harness.run(self.root, "Draft a confirmation email.", Verification(("check",)))

        self.assertEqual((report.status, report.settings["draft_plan"]), ("verified", "local_verified"))
        self.assertEqual(schemas[0]["properties"]["sections"]["required"], ["opening"])
        self.assertEqual(workers.drafts[0].count(source), 1)
        self.assertIn(source, (self.root / "draft.txt").read_text())
        self.assertEqual(len(frontier.calls), 1)
        self.assertIn(source, frontier.calls[0][1])
        self.assertNotIn(_ADDRESS, frontier.calls[0][1])
        self.assertEqual(frontier.calls[0][0], "final_review")

    def test_declared_recipient_is_bound_locally_and_reviewed_under_cocoon(self):
        competitor = "outsider@example.org"
        source = f"Copie demandée DR-624 par {competitor}.\nHabilitation active DR-624 : {_ADDRESS}\n"
        (self.root / "policy.md").write_text(source)
        scope = _SCOPE | {"recipient_source": {"source": "policy.md", "starts_with": "Habilitation active "}}
        task = "Rédige un courriel local. Commence par « À: » avec une seule adresse, puis « Objet: » avec la référence DR-624."
        expected = f"À: {_ADDRESS}\nObjet: Dossier DR-624\n\nBonjour.\n\nDate 2028-04-15.\n"

        class Oracle:
            def run(self, root, *_args, **_kwargs):
                valid = (root / "draft.txt").read_text() == expected
                return CommandResult(int(not valid), "Verified" if valid else "AssertionError: Expected approved draft")

        def respond(phase, _prompt):
            if phase == "draft_plan":
                return json.dumps({"headers": {"Objet": "Dossier DR-624"},
                                   "sections": {"opening": "Bonjour.", "schedule": "Date 2028-04-15."}})
            return '{"action":"finish"}'

        frontier = FixtureFrontier(respond)
        frontier.input_bytes = 4000
        report = Harness(Oracle(), frontier, FixtureWorkers(None), max_calls=2, profile="enterprise",
                         cocoon="full", worker_policy="none", draft_plan=scope).run(
                             self.root, task, Verification(("check",)))

        self.assertEqual((report.status, report.settings["draft_plan"]), ("verified", "frontier_verified"))
        self.assertEqual([phase for phase, *_ in frontier.calls], ["draft_plan", "final_review"])
        self.assertEqual(frontier.calls[0][2]["format_schema"]["properties"]["headers"]["required"], ["Objet"])
        for _, prompt, _ in frontier.calls:
            self.assertNotIn(_ADDRESS, prompt)
            self.assertNotIn(competitor, prompt)
        self.assertIn("À: __COCOON_", json.loads(frontier.calls[1][1])["draft"])
        self.assertEqual((self.root / "draft.txt").read_text(), expected)
        self.assertEqual((self.root / "policy.md").read_text(), source)

    def test_generic_writer_cannot_bypass_the_declared_recipient_or_envelope(self):
        (self.root / "policy.md").write_text(f"Habilitation active DR-624 : {_ADDRESS}\n")
        scope = _SCOPE | {"recipient_source": {"source": "policy.md", "starts_with": "Habilitation active "}}
        task = "Rédige un courriel. Commence par « À: » avec une seule adresse, puis « Objet: » avec la référence DR-624."

        class PermissiveCheck:
            def run(self, root, *_args, **_kwargs):
                return CommandResult(int("Bonjour." not in (root / "draft.txt").read_text()), "Checked body")

        class GenericWriter(FixtureWorkers):
            draft_chat = None

            def run(self, kind, root, *_args, **_kwargs):
                if kind == "tarantula":
                    (root / "draft.txt").write_text(draft)
                return super().run(kind)

        for draft in ("À: outsider@example.org\nObjet: DR-624\n\nBonjour.\n",
                      f"À: {_ADDRESS}\nCc: outsider@example.org\n\nBonjour.\n"):
            with self.subTest(draft=draft):
                (self.root / "draft.txt").write_text("OLD UNTRUSTED DRAFT\n")
                frontier = FixtureFrontier(lambda _phase, _prompt: '{"action":"finish"}')
                report = Harness(PermissiveCheck(), frontier, GenericWriter(None), max_calls=1,
                                 profile="enterprise", draft_plan=scope).run(
                                     self.root, task, Verification(("check",)))
                self.assertEqual(report.status, "failed")
                self.assertEqual(report.verification["code"], 1)
                self.assertIn("declared draft fields", report.verification["output"])

    def test_generic_worker_cannot_verify_a_paraphrase_of_the_fixed_clause(self):
        source = "Date 2028-04-15."
        replacement = "Le rendez-vous aura lieu le 2028-04-15."
        (self.root / "schedule.txt").write_text(source + "\n")
        scope = _SCOPE | {"fixed_sections": {"schedule": {"source": "schedule.txt", "starts_with": "Date "}}}

        class ParaphrasingWorker(FixtureWorkers):
            draft_chat = None

            def run(self, kind, root, *_args, **_kwargs):
                if kind == "tarantula":
                    (root / "draft.txt").write_text(f"À: {_ADDRESS}\nObjet: Rendez-vous\n\nBonjour.\n\n{replacement}\n")
                return super().run(kind)

        class AcceptsEitherForm:
            def run(self, root, *_args, **_kwargs):
                draft = (root / "draft.txt").read_text()
                return CommandResult(int(not (source in draft or replacement in draft)), "Check")

        frontier = FixtureFrontier(lambda _phase, _prompt: '{"action":"finish"}')
        harness = Harness(AcceptsEitherForm(), frontier, ParaphrasingWorker(None), max_calls=1,
                          profile="enterprise", draft_plan=scope)
        report = harness.run(self.root, "Draft a confirmation email.", Verification(("check",)))

        self.assertEqual(report.status, "failed")
        self.assertEqual(report.verification["code"], 1)
        self.assertIn("declared draft clauses", report.verification["output"])

    def test_fixed_clause_requires_independent_verification(self):
        scope = _SCOPE | {"fixed_sections": {"schedule": {"source": "schedule.txt", "starts_with": "The approved"}}}
        workers = FixtureWorkers(lambda _attempt: draft_reply())
        frontier = FixtureFrontier(lambda _phase, _prompt: '{"action":"finish"}')
        harness = Harness(None, frontier, workers, max_calls=1, profile="enterprise", draft_plan=scope)

        with self.assertRaisesRegex(ValueError, "independent check"):
            harness.run(self.root, "Draft a confirmation email.")
        self.assertEqual(workers.workers, [])
        self.assertEqual(frontier.calls, [])

    def test_frontier_format_retry_can_correct_an_empty_section_or_a_long_body(self):
        class NoLocalDraft(FixtureWorkers):
            draft_chat = None

        for body, reason, hint in (
            ("", "empty_section", 'Fill the required body section "opening"'),
            ("bad-draft-only " * 32, "word_limit", "Draft body exceeds its word limit"),
        ):
            with self.subTest(reason=reason):
                old = b"OLD UNTRUSTED DRAFT\n"
                (self.root / "draft.txt").write_bytes(old)
                malformed = json.loads(draft_reply())
                malformed["sections"][0] = body
                requests = []

                def respond(phase, prompt):
                    if phase in {"review", "final_review"}:
                        return '{"action":"finish"}'
                    requests.append(prompt)
                    self.assertEqual((self.root / "draft.txt").read_bytes(), old)
                    if len(requests) == 1:
                        return json.dumps(malformed)
                    self.assertIn(hint, prompt)
                    self.assertNotIn("bad-draft-only", prompt)
                    return draft_reply()

                frontier = FixtureFrontier(respond)
                harness = Harness(FixtureOracle(), frontier, NoLocalDraft(None), max_calls=3,
                                  profile="enterprise", draft_plan=_SCOPE)
                report = harness.run(self.root, "Draft a confirmation email.", Verification(("check",)))

                self.assertEqual(report.status, "verified")
                self.assertEqual(len(requests), 2)
                first, second, review = report.frontier_phases
                self.assertEqual(first["format_reason"], reason)
                self.assertEqual(second["format_retry"], reason)
                self.assertEqual(review["action"], "finish")

    def test_frontier_fallback_uses_masked_sources_and_omits_local_diagnostics(self):
        workers = FixtureWorkers(lambda attempt: draft_reply("2028-04-14"))

        def respond(phase, prompt):
            self.assertNotIn(_ADDRESS, prompt)
            self.assertNotIn("diagnostic@private.example", prompt)
            if phase == "draft_plan":
                alias = re.search(r"__COCOON_[0-9a-f]{16}_[1-9]\d*__", prompt).group()
                return draft_reply(address=alias)
            return '{"action":"finish"}'

        frontier = FixtureFrontier(respond)
        harness = Harness(FixtureOracle(), frontier, workers, max_calls=4, profile="enterprise",
                          strategy="auto", cocoon="full", draft_plan=_SCOPE)
        report = harness.run(self.root, "Draft a confirmation email.", Verification(("check",)))
        self.assertEqual((report.status, report.settings["draft_plan"]), ("verified", "frontier_verified"))
        self.assertEqual([phase for phase, *_rest in frontier.calls], ["draft_plan", "review"])
        schema = frontier.calls[0][2]["format_schema"]
        self.assertEqual(schema["properties"]["headers"]["required"], ["À", "Objet"])
        self.assertEqual(schema["properties"]["sections"]["required"], ["opening", "schedule"])
        self.assertFalse(frontier.calls[-1][2]["light_review"])
        self.assertEqual(workers.workers, ["spider"])
        self.assertIn(f"À: {_ADDRESS}", (self.root / "draft.txt").read_text())

    def test_only_first_frontier_draft_gets_the_closed_local_hint(self):
        old_draft = (self.root / "draft.txt").read_bytes()
        schedule_hint = "Recheck the applicable dates, times and deadlines"
        commitment_hint = "Recheck which commitments the supplied sources authorize"

        class ScheduleOracle(FixtureOracle):
            def run(_self, root, *_args, **_kwargs):
                outcome = super().run(root)
                if outcome.code == 0:
                    return outcome
                draft = (root / "draft.txt").read_text()
                reason = "commitment" if "2028-04-16" in draft else "schedule"
                return CommandResult(1, _DIAGNOSTIC + f"\nGAMMA_DRAFT_REJECT: {reason}")

        for masking in (True, False):
            with self.subTest(masking=masking):
                (self.root / "draft.txt").write_bytes(old_draft)
                local_reply = draft_reply("2028-04-14").replace("Bonjour.", _LOCAL_DRAFT_SENTINEL)
                workers = FixtureWorkers(lambda _attempt: local_reply)
                proposals = []

                def respond(phase, prompt):
                    self.assertNotIn(_DIAGNOSTIC, prompt)
                    self.assertNotIn(_LOCAL_DRAFT_SENTINEL, prompt)
                    self.assertNotIn("GAMMA_DRAFT_REJECT", prompt)
                    if phase != "draft_plan":
                        return '{"action":"finish"}'
                    self.assertEqual((self.root / "draft.txt").read_bytes(), old_draft)
                    if masking:
                        self.assertNotIn(_ADDRESS, prompt)
                        address = re.search(r"__COCOON_[0-9a-f]{16}_[1-9]\d*__", prompt).group()
                    else:
                        address = _ADDRESS
                    proposals.append(prompt)
                    if len(proposals) == 1:
                        self.assertIn(schedule_hint, prompt)
                        self.assertNotIn(commitment_hint, prompt)
                        return draft_reply("2028-04-16", address=address)
                    self.assertNotIn(schedule_hint, prompt)
                    self.assertIn(commitment_hint, prompt)
                    return draft_reply(address=address)

                frontier = FixtureFrontier(respond)
                harness = Harness(ScheduleOracle(), frontier, workers, max_calls=4, profile="enterprise",
                                  strategy="auto", cocoon="full" if masking else "false", draft_plan=_SCOPE)
                report = harness.run(self.root, "Draft a confirmation email.", Verification(("check",)))
                self.assertEqual((report.status, report.settings["draft_plan"]), ("verified", "frontier_verified"))
                self.assertEqual([phase for phase, *_rest in frontier.calls], ["draft_plan", "draft_plan", "review"])
                first, second, review = report.frontier_phases
                self.assertEqual(first["local_oracle_hint"], "schedule")
                self.assertNotIn("local_oracle_hint", second)
                self.assertEqual(report.workers[-1]["draft_oracle_reasons"], ["schedule", "schedule"])
                self.assertEqual(review["action"], "finish")
                self.assertEqual(workers.workers, ["spider"])

    def test_local_draft_hint_never_displaces_the_masked_request_at_the_byte_limit(self):
        class ScheduleOracle(FixtureOracle):
            def run(_self, root, *_args, **_kwargs):
                outcome = super().run(root)
                return outcome if outcome.code == 0 else CommandResult(1, "GAMMA_DRAFT_REJECT: schedule")

        task = "Draft a confirmation email."
        workspace = Workspace(self.root)
        policy = resolve_cocoon("full", task, profile="enterprise")
        old_draft = (self.root / "draft.txt").read_bytes()
        for extra in (0, 512):
            with self.subTest(extra=extra):
                (self.root / "draft.txt").write_bytes(old_draft)
                prepared = prepare_draft_plan(workspace, _SCOPE, task)
                masker = CocoonRedactor()
                base = masker.mask_text(prepared.prompt)
                cap = len((DRAFT_PLAN_SYSTEM + base).encode()) + extra
                workers = FixtureWorkers(lambda _attempt: draft_reply("2028-04-14"))

                def respond(_phase, prompt):
                    self.assertNotIn(_ADDRESS, prompt)
                    self.assertLessEqual(len((DRAFT_PLAN_SYSTEM + prompt).encode()), cap)
                    if extra:
                        self.assertIn("Recheck the applicable dates", prompt)
                    else:
                        self.assertEqual(prompt, base)
                    address = re.search(r"__COCOON_[0-9a-f]{16}_[1-9]\d*__", prompt).group()
                    return draft_reply(address=address)

                frontier = FixtureFrontier(respond)
                verifier = Verification(("check",))
                harness = Harness(ScheduleOracle(), frontier, workers, max_calls=2, profile="enterprise")
                turns = []
                result = harness._try_draft_plan(workspace, prepared, verifier, workers, [], turns, policy=policy,
                                                 masker=masker, input_bytes=cap, limits={}, frontier_attempts=1)
                self.assertEqual(result, "frontier_verified")
                self.assertEqual(len(frontier.calls), 1)
                self.assertEqual(turns[0].get("local_oracle_hint"), "schedule" if extra else None)

    def test_confirmed_frontier_rejection_retries_with_closed_feedback_and_keeps_review(self):
        scope = _SCOPE | {"sections": ["opening", "schedule", "signature"]}
        signature = "Équipe validation."
        bad_signature = "Service non autorisé."
        old_draft = (self.root / "draft.txt").read_bytes()
        (self.root / "schedule.txt").write_text(f"The approved date is 2028-04-15. Sign as {signature}\n")

        def signed_reply(address, sender):
            data = json.loads(draft_reply(address=address))
            data["sections"].append(sender)
            return json.dumps(data, ensure_ascii=False)

        class SignatureOracle:
            def run(_self, root, *_args, **_kwargs):
                draft = (root / "draft.txt").read_text()
                if draft == f"À: {_ADDRESS}\nObjet: Rendez-vous\n\nBonjour.\n\nDate 2028-04-15.\n\n{signature}\n":
                    return CommandResult(0, "Verified")
                return CommandResult(1, _DIAGNOSTIC + "\nAssertionError: Signature incorrecte")

        for masking in (True, False):
            with self.subTest(masking=masking):
                (self.root / "draft.txt").write_bytes(old_draft)
                workers = FixtureWorkers(lambda _attempt: signed_reply(_ADDRESS, _LOCAL_DRAFT_SENTINEL))
                proposals = []

                def respond(phase, prompt):
                    self.assertNotIn(_DIAGNOSTIC, prompt)
                    self.assertNotIn("diagnostic@private.example", prompt)
                    self.assertNotIn(_LOCAL_DRAFT_SENTINEL, prompt)
                    if masking:
                        self.assertNotIn(_ADDRESS, prompt)
                    if phase != "draft_plan":
                        return '{"action":"finish"}'
                    address = (_ADDRESS if not masking else
                               re.search(r"__COCOON_[0-9a-f]{16}_[1-9]\d*__", prompt).group())
                    if not proposals:
                        proposals.append(signed_reply(address, bad_signature))
                        return proposals[0]
                    self.assertEqual((self.root / "draft.txt").read_bytes(), old_draft)
                    self.assertIn("Use the sender name and role explicitly authorized", prompt)
                    self.assertNotIn("Signature incorrecte", prompt)
                    if masking:
                        prior = prompt.split("Your prior draft fields (untrusted evidence):\n", 1)[1]
                        self.assertEqual(json.loads(prior), json.loads(proposals[0]))
                    else:
                        self.assertNotIn("Your prior draft fields", prompt)
                        self.assertNotIn(bad_signature, prompt)
                    return signed_reply(address, signature)

                frontier = FixtureFrontier(respond)
                harness = Harness(SignatureOracle(), frontier, workers, max_calls=3, profile="enterprise",
                                  strategy="auto", cocoon="full" if masking else "false", draft_plan=scope)
                report = harness.run(self.root, "Draft a confirmation email.", Verification(("check",)))
                self.assertEqual((report.status, report.settings["draft_plan"]), ("verified", "frontier_verified"))
                self.assertEqual([phase for phase, *_ in frontier.calls], ["draft_plan", "draft_plan", "final_review"])
                first, second, review = report.frontier_phases
                self.assertEqual(first["oracle_reason"], "sender_signature")
                self.assertTrue(second["oracle_retry"])
                self.assertIs(second["prior_candidate_shown"], masking)
                self.assertEqual(review["action"], "finish")
                self.assertNotIn(_DIAGNOSTIC, json.dumps(report.frontier_phases))
                self.assertEqual(workers.workers, ["spider"])

    def test_no_frontier_retry_after_timeout_or_without_a_reserved_review_call(self):
        for limit, oracle_code, timed_out in ((2, 1, False), (4, 1, True), (4, 2, False)):
            with self.subTest(limit=limit, oracle_code=oracle_code, timed_out=timed_out):
                class UnavailableAfterWrite:
                    def run(_self, root, *_args, **_kwargs):
                        if (root / "draft.txt").read_text().startswith("OLD"):
                            return CommandResult(1, "Unwritten draft")
                        return CommandResult(oracle_code, _DIAGNOSTIC, timed_out=timed_out)

                workers = FixtureWorkers(lambda _: "{}")

                def respond(phase, prompt):
                    self.assertNotIn("Independent check rejected the draft.", prompt)
                    return draft_reply() if phase == "draft_plan" else '{"action":"stop"}'

                frontier = FixtureFrontier(respond)
                harness = Harness(UnavailableAfterWrite(), frontier, workers, max_calls=limit, profile="enterprise",
                                  strategy="auto", draft_plan=_SCOPE)
                report = harness.run(self.root, "Draft a confirmation email.", Verification(("check",)))
                self.assertEqual([phase for phase, *_ in frontier.calls], ["draft_plan", "work"])
                self.assertEqual(report.settings["draft_plan"], "rejected")
                self.assertEqual((self.root / "draft.txt").read_text(), "OLD UNTRUSTED DRAFT\n")

    def test_retry_uses_closed_codes_and_a_generic_fallback(self):
        for output, reason in ((_DIAGNOSTIC + "\nGAMMA_DRAFT_REJECT: schedule", "schedule"),
                               (_DIAGNOSTIC + "\nAssertionError: GAMMA_DRAFT_REJECT: recipient", "recipient"),
                               ("AssertionError: GAMMA_DRAFT_REJECT: reply_steps", "reply_steps"),
                               ("AssertionError: GAMMA_DRAFT_REJECT: amount", "amount"),
                               ("Signature incorrecte: " + _DIAGNOSTIC, "recheck"),
                               ("AssertionError: GAMMA_DRAFT_REJECT: recipient " + _DIAGNOSTIC, "recheck"),
                               ("GAMMA_DRAFT_REJECT: " + _DIAGNOSTIC, "recheck")):
            with self.subTest(reason=reason):
                self.assertEqual(_oracle_retry_reason({"code": 1, "output": output}), reason)

    def test_auto_draft_retries_in_the_economical_budget_with_its_complete_dossier(self):
        task = "Draft a confirmation email."
        workspace = Workspace(self.root)
        policy = self.root / "policy.md"
        size = len((DRAFT_PLAN_SYSTEM + prepare_draft_plan(workspace, _SCOPE, task).prompt).encode())
        with policy.open("a", encoding="utf-8") as handle:
            handle.write("x" * (3910 - size))

        drafts = []

        def respond(phase, prompt):
            if phase == "draft_plan":
                drafts.append(prompt)
                return draft_reply("2028-04-14" if len(drafts) == 1 else "2028-04-15")
            return '{"action":"finish"}'

        frontier = FixtureFrontier(respond)
        frontier.provider, frontier.model = "anthropic", "claude-haiku-5-5"
        report = Harness(FixtureOracle(), frontier, FixtureWorkers(lambda _attempt: self.fail("Worker disabled")),
                         max_calls=16, profile="enterprise", strategy="auto",
                         worker_policy="none", draft_plan=_SCOPE, cocoon="false").run(
                             self.root, task, Verification(("check",)))
        self.assertEqual(report.settings["route"]["mode"], "econome")
        self.assertEqual([phase for phase, _, _ in frontier.calls], ["draft_plan", "draft_plan", "draft_review"])
        self.assertEqual(drafts[1], drafts[0] + "\n\nCheck failed (recheck). Recheck sources. Return full JSON.")
        self.assertLessEqual(len((DRAFT_PLAN_SYSTEM + drafts[1]).encode()), 4000)
        self.assertNotIn("diagnostic@private.example", drafts[1])
        self.assertNotIn("2028-04-14", drafts[1])
        self.assertEqual((report.status, report.verification["code"]), ("verified", 0))

    def test_generation_brief_keeps_the_complete_first_review_and_uses_only_the_configured_wider_limit(self):
        source = f"Habilitation active DR-624 : {_ADDRESS}\n" + "x" * 2500
        (self.root / "policy.md").write_text(source)
        scope = _SCOPE | {"recipient_source": {"source": "policy.md", "starts_with": "Habilitation active "},
                          "generation_brief": "Rédige les deux paragraphes de suivi."}
        task = "Rédige un suivi. Commence par « Objet: » avec la référence DR-624.\n" + "f" * 1000
        expected_draft = f"À: {_ADDRESS}\nObjet: Dossier DR-624\n\nBonjour.\n\nDate 2028-04-15.\n"

        class Oracle:
            def run(self, root, *_args, **_kwargs):
                valid = (root / "draft.txt").read_text() == expected_draft
                return CommandResult(int(not valid), "Verified" if valid else "AssertionError: Expected approved draft")

        def respond(phase, _prompt):
            if phase == "draft_plan":
                return json.dumps({"headers": {"Objet": "Dossier DR-624"},
                                   "sections": {"opening": "Bonjour.", "schedule": "Date 2028-04-15."}})
            return '{"action":"finish"}'

        for limit in (4000, 8000):
            with self.subTest(limit=limit):
                (self.root / "draft.txt").write_text("OLD UNTRUSTED DRAFT\n")
                frontier = FixtureFrontier(respond)
                frontier.input_bytes = limit
                report = Harness(Oracle(), frontier, FixtureWorkers(None), max_calls=2, strategy="auto",
                                 profile="enterprise", cocoon="full", worker_policy="none", draft_plan=scope).run(
                                     self.root, task, Verification(("check",)))
                self.assertEqual(report.settings["route"]["mode"], "econome")
                self.assertEqual(frontier.calls[0][0], "draft_plan")
                self.assertTrue(frontier.calls[0][1].startswith(scope["generation_brief"]))
                self.assertNotIn(task, frontier.calls[0][1])
                self.assertEqual(frontier.calls[0][2]["input_bytes"], 4000)
                if limit == 4000:
                    self.assertEqual(report.status, "stopped")
                    self.assertEqual(len(frontier.calls), 1)
                else:
                    self.assertEqual(report.status, "verified")
                    self.assertEqual(len(frontier.calls), 2)
                    phase, wire, options = frontier.calls[1]
                    self.assertEqual(phase, "final_review")
                    self.assertGreater(len((DRAFT_FINAL_REVIEW_SYSTEM + wire).encode()), 4000)
                    self.assertEqual(options["input_bytes"], 8000)
                    packet = json.loads(wire)
                    self.assertEqual(packet["task"], task)
                    self.assertEqual(len(packet["sources"]), 2)
                    self.assertIn("x" * 2500, packet["sources"][0])
                    self.assertNotIn(_ADDRESS, wire)
                    self.assertTrue(report.frontier_phases[-1]["complete_draft_review"])
                    self.assertEqual(report.frontier_phases[-1]["draft_review_input_bytes"], 8000)

    def test_compact_retry_checks_exact_utf8_bound_and_preserves_confidentiality(self):
        prompt = "Dossier complet.\n" + "é" * 1500
        prior = json.dumps({"headers": ["source@example.org", "Rendez-vous"],
                            "sections": ["Bonjour.", "Donnée du brouillon précédent."]}, ensure_ascii=False)
        for reason in ("recheck", "confidentiality"):
            with self.subTest(reason=reason):
                compact = prompt + f"\n\nCheck failed ({reason}). Recheck sources. Return full JSON."
                bound = len((DRAFT_PLAN_SYSTEM + compact).encode("utf-8"))
                masker = CocoonRedactor()
                request, shown = draft_retry_request(prompt, prior, reason, root=self.root,
                                                     masker=masker, input_bytes=bound)
                self.assertEqual((request, shown), (compact, False))
                self.assertNotIn("source@example.org", request)
                self.assertEqual(masker.redacted_count, 0)
                self.assertEqual(draft_retry_request(prompt, prior, reason, root=self.root,
                                                     masker=masker, input_bytes=bound - 1), (None, False))

    def test_retry_keeps_closed_feedback_if_priors_do_not_fit_or_are_not_privacy_safe(self):
        masker = CocoonRedactor()
        prompt = masker.mask_text(f"Contact: {_ADDRESS}.")
        alias = re.search(r"__COCOON_[0-9a-f]{16}_[1-9]\d*__", prompt).group()
        args = {"root": self.root, "input_bytes": 8000}
        reply = draft_reply(address=alias)
        minimal, shown = draft_retry_request(prompt, reply, "schedule", masker=None, **args)
        self.assertFalse(shown)
        _, shown = draft_retry_request(prompt, reply, "schedule", masker=masker, **args)
        self.assertTrue(shown)
        bounded = args | {"input_bytes": len((DRAFT_PLAN_SYSTEM + minimal).encode())}
        self.assertEqual(draft_retry_request(prompt, reply, "schedule", masker=masker, **bounded), (minimal, False))
        private_reply = draft_reply(address="unsupplied@private.example")
        self.assertEqual(draft_retry_request(prompt, private_reply, "schedule", masker=masker, **args), (minimal, False))

    def test_confidentiality_retry_omits_prior_even_when_cocoon_accepts_it(self):
        masker = CocoonRedactor()
        prompt = masker.mask_text(f"Contact: {_ADDRESS}.")
        alias = re.search(r"__COCOON_[0-9a-f]{16}_[1-9]\d*__", prompt).group()
        prior = json.loads(draft_reply(address=alias))
        prior["sections"][0] = "INTERNAL-DECISION-NON-PII"
        request, shown = draft_retry_request(prompt, json.dumps(prior), "confidentiality",
                                             root=self.root, masker=masker, input_bytes=8000)
        self.assertFalse(shown)
        self.assertNotIn("INTERNAL-DECISION-NON-PII", request)
        self.assertIn("Remove internal-only references", request)
