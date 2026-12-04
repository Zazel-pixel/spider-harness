"""Deterministic probe of persisted Mutant guidance with simulated workers."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mygalia.cli import style_path
from mygalia.harness import Harness, Verification
from mygalia.modes import LocalStyle
from mygalia.models import Usage
from mygalia.workers import WorkerReport
from test_workflow_modes import FixtureCheck, FixtureFrontier


GUIDANCE = "Trace each caller before changing an interface and verify the smallest consistent fix."
PRIOR_GUIDANCE = "Reproduce the reported behavior with a representative small input."


class WaitingWorkers:
    def __init__(self, *, repair_on=None, expose_style=True):
        self.calls = []
        self.repair_on = repair_on
        self.expose_style = expose_style

    def run(self, worker, root, instruction, *, repair=False, expected_style=None, **_kwargs):
        self.calls.append((worker, instruction))
        if worker == "spider":
            return WorkerReport(worker, 0, {"files": ["app.py"], "links": []}, Usage())
        count = sum(kind == "tarantula" for kind, _ in self.calls)
        if repair and count == self.repair_on:
            (root / "app.py").write_text("value = 2\n")
        return WorkerReport(worker, 0, {}, Usage(),
                            style_reply_observed=self.expose_style and bool(expected_style and expected_style in instruction))


class MutantPersistenceProbe(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.alpha, self.beta = self.base / "alpha", self.base / "beta"
        for root in (self.alpha, self.beta):
            root.mkdir()
            self.reset(root)

    def reset(self, root):
        (root / "app.py").write_text("value = 1\n")

    def invoke(self, root, path, task, actions, *, repair_on=None, profile="code", cocoon="false", workers=None):
        frontline = FixtureFrontier(actions)
        if workers is None:
            workers = WaitingWorkers(repair_on=repair_on)
        report = Harness(FixtureCheck(), frontline, workers, max_calls=len(actions), mutant=True,
                         profile=profile, cocoon=cocoon, style_file=path).run(
            root, task, Verification(("verify",)),
        )
        return report, frontline.calls, workers.calls

    def test_learn_review_reuse_clear_and_keep_default_roots_isolated(self):
        with patch("mygalia.cli.Path.home", return_value=self.base):
            alpha_style, beta_style = (style_path(root, None) for root in (self.alpha, self.beta))
        self.assertNotEqual(alpha_style, beta_style)
        learn = {"action": "mutate", "operation": "set", "style": GUIDANCE}
        review = {"action": "inspect", "items": [{"kind": "read", "path": "app.py"}]}
        finish = {"action": "finish"}
        stop = {"action": "stop"}
        report, calls, workers = self.invoke(self.alpha, alpha_style, "Set value to two", [learn, review, finish],
                                              repair_on=2)
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.settings["style_changes"], ["set"])
        self.assertEqual([phase for phase, _ in calls], ["mutant_work", "review", "final_review"])
        self.assertEqual([phase["action"] for phase in report.frontier_phases], ["mutate", "inspect", "finish"])
        self.assertIn("value = 2", calls[-1][1]["evidence"])
        self.assertEqual([worker for worker, _ in workers], ["spider", "tarantula", "spider", "tarantula"])
        self.assertIn("Updated Spider map", workers[-1][1])
        self.assertIn(GUIDANCE, workers[-1][1])
        self.assertEqual(json.loads(alpha_style.read_text())["style"], GUIDANCE)

        _, beta_calls, beta_workers = self.invoke(self.beta, beta_style, "Change the numeric target", [stop])
        self.assertNotIn(GUIDANCE, json.dumps([beta_calls, beta_workers]))
        self.assertFalse(beta_style.exists())

        self.reset(self.alpha)
        clear = {"action": "mutate", "operation": "clear"}
        report, calls, workers = self.invoke(self.alpha, alpha_style, "Correct the selected value", [clear, finish],
                                              repair_on=2)
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.settings["style_changes"], ["clear"])
        self.assertEqual(calls[0][1]["local_style"], GUIDANCE)
        self.assertIn(GUIDANCE, workers[1][1])
        self.assertNotIn(GUIDANCE, workers[3][1])
        self.assertEqual(json.loads(alpha_style.read_text())["style"], "")

        self.reset(self.alpha)
        _, calls, workers = self.invoke(self.alpha, alpha_style, "Check the next task", [stop])
        self.assertNotIn(GUIDANCE, json.dumps([calls, workers]))

    def test_operator_can_share_a_safe_style_by_explicit_path(self):
        shared = self.base / "shared.json"
        alpha_style, beta_style = (style_path(root, shared) for root in (self.alpha, self.beta))
        report, _, _ = self.invoke(self.alpha, alpha_style, "Set value to two", [
            {"action": "mutate", "operation": "set", "style": GUIDANCE}, {"action": "finish"},
        ], repair_on=2)
        self.assertEqual(report.status, "verified")
        _, calls, workers = self.invoke(self.beta, beta_style, "Independently change the number", [{"action": "stop"}])
        self.assertNotIn("local_style", calls[0][1])
        self.assertIn(GUIDANCE, workers[1][1])

    def test_failed_provisional_set_preserves_style_for_the_next_job(self):
        path = self.base / "style.json"
        original = json.dumps({"version": 1, "style": PRIOR_GUIDANCE}).encode()
        path.write_bytes(original)
        learn = {"action": "mutate", "operation": "set", "style": GUIDANCE}

        report, _, workers = self.invoke(self.alpha, path, "Set value to two", [learn, {"action": "stop"}])

        self.assertEqual(report.verification["code"], 1)
        self.assertEqual(report.settings["style_changes"], ["set"])
        self.assertIn(GUIDANCE, workers[-1][1])
        self.assertEqual(path.read_bytes(), original)
        _, _, workers = self.invoke(self.alpha, path, "Check the next task", [{"action": "stop"}])
        self.assertIn(PRIOR_GUIDANCE, workers[-1][1])
        self.assertNotIn(GUIDANCE, workers[-1][1])

    def test_green_provisional_set_without_closure_stays_off_disk(self):
        path = self.base / "style.json"
        learn = {"action": "mutate", "operation": "set", "style": GUIDANCE}

        report, calls, workers = self.invoke(
            self.alpha, path, "Set value to two", [learn, {"action": "stop"}], repair_on=2,
        )

        self.assertEqual((report.status, report.verification["code"]), ("stopped", 0))
        self.assertEqual(report.settings["style_changes"], ["set"])
        self.assertEqual(calls[-1][0], "final_review")
        self.assertIn(GUIDANCE, workers[-1][1])
        self.assertFalse(path.exists())

    def test_completed_retry_without_a_measured_style_reply_does_not_replace_the_style(self):
        path = self.base / "style.json"
        original = json.dumps({"version": 1, "style": PRIOR_GUIDANCE}).encode()
        path.write_bytes(original)
        workers = WaitingWorkers(repair_on=2, expose_style=False)
        learn = {"action": "mutate", "operation": "set", "style": GUIDANCE}

        report, _, calls = self.invoke(self.alpha, path, "Set value to two", [learn, {"action": "finish"}],
                                       workers=workers)

        self.assertIn(GUIDANCE, calls[-1][1])
        self.assertEqual((report.status, report.verification["code"]), ("verified", 0))
        self.assertFalse(report.frontier_phases[0]["style_reply_observed"])
        self.assertEqual(report.frontier_phases[0]["style_persistence"], "retry_style_unobserved")
        self.assertEqual(path.read_bytes(), original)

    def test_supervisor_closure_of_a_different_revision_does_not_persist_the_set(self):
        path = self.base / "style.json"
        original = json.dumps({"version": 1, "style": PRIOR_GUIDANCE}).encode()
        path.write_bytes(original)

        reviewed = "value = 2\n# Clarify the configured value.\n"

        class ReviewRepair(WaitingWorkers):
            def run(self, worker, root, instruction, *, repair=False, **kwargs):
                result = super().run(worker, root, instruction, repair=repair, **kwargs)
                if worker == "tarantula" and repair and "Supervisor repair direction:" in instruction:
                    (root / "app.py").write_text(reviewed)
                return result

        learn = {"action": "mutate", "operation": "set", "style": GUIDANCE}
        repair = {"action": "repair", "path": "app.py", "quote": "value = 2",
                  "summary": "Clarify the configured value in the source."}
        report, _, workers = self.invoke(
            self.alpha, path, "Set value to two and keep the configuration clear.",
            [learn, repair, {"action": "finish"}], workers=ReviewRepair(repair_on=2),
        )

        self.assertEqual((report.status, report.verification["code"]), ("verified", 0))
        self.assertEqual([phase["action"] for phase in report.frontier_phases], ["mutate", "repair", "finish"])
        self.assertEqual(report.settings["style_changes"], ["set"])
        self.assertIn(GUIDANCE, workers[-2][1])
        self.assertIn(PRIOR_GUIDANCE, workers[-1][1])
        self.assertNotIn(GUIDANCE, workers[-1][1])
        self.assertEqual((self.alpha / "app.py").read_text(), reviewed)
        self.assertEqual(path.read_bytes(), original)

    def test_provisional_set_preserves_an_external_write_during_a_successful_retry(self):
        path = self.base / "style.json"
        original = json.dumps({"version": 1, "style": PRIOR_GUIDANCE}).encode()
        path.write_bytes(original)
        replacement = b'{"version":1,"style":"Confirm the smallest representative scenario."}\n'
        case = self

        class ExternalWrite(WaitingWorkers):
            def run(self, worker, root, instruction, *, repair=False, **kwargs):
                result = super().run(worker, root, instruction, repair=repair, **kwargs)
                if worker == "tarantula" and repair:
                    case.assertEqual(path.read_bytes(), original)
                    path.write_bytes(replacement)
                    path.chmod(0o640)
                return result

        learn = {"action": "mutate", "operation": "set", "style": GUIDANCE}
        report, _, workers = self.invoke(
            self.alpha, path, "Set value to two", [learn, {"action": "finish"}],
            workers=ExternalWrite(repair_on=2),
        )

        self.assertEqual((report.status, report.verification["code"]), ("verified", 0))
        self.assertEqual(report.settings["style_changes"], ["set"])
        self.assertEqual(report.frontier["calls"], 2)
        self.assertIn(GUIDANCE, workers[-1][1])
        self.assertEqual(path.read_bytes(), replacement)
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_existing_private_data_cannot_leave_the_style_file_and_can_be_cleared(self):
        path = self.base / "legacy.json"
        fixtures = ("Previous contact: fixture-contact@example.invalid", f"Open {self.alpha}/app.py",
                    "Open app.py", "Open /var/tmp/private.txt", "Bearer " + "FAKE" * 8)
        for private_text in fixtures:
            path.write_text(json.dumps({"version": 1, "style": private_text}))
            self.reset(self.alpha)
            report, calls, workers = self.invoke(self.alpha, path, "Correct the selected number", [
                {"action": "mutate", "operation": "clear"}, {"action": "finish"},
            ], repair_on=2)
            self.assertEqual(report.status, "verified")
            self.assertEqual(report.settings["style_changes"], ["clear"])
            self.assertEqual(calls[0][1]["local_style"], "")
            self.assertNotIn(private_text, json.dumps([calls, workers, report.report()]))
            self.assertEqual(json.loads(path.read_text()), {"version": 1, "style": ""})

    def test_clear_preserves_a_new_external_style(self):
        path = self.base / "style.json"
        path.write_text(json.dumps({"version": 1, "style": GUIDANCE}))
        replacement = b'{"version":1,"style":"Reproduce failures with representative small inputs."}\n'

        def external_update(_packet):
            path.write_bytes(replacement)
            path.chmod(0o640)
            return {"action": "mutate", "operation": "clear"}

        report, _, workers = self.invoke(
            self.alpha, path, "Correct the selected number", [external_update, {"action": "stop"}],
        )
        self.assertEqual(report.settings["style_changes"], ["clear"])  # essai fait, non enregistré
        self.assertEqual(path.read_bytes(), replacement)
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        self.assertEqual([kind for kind, _ in workers], ["spider", "tarantula", "spider", "tarantula"])

    def test_style_writes_apply_the_same_privacy_filter_without_cocoon(self):
        path = self.base / "new-style.json"
        for private_text in ("Previous contact: fixture-contact@example.invalid", f"Open {self.alpha}/app.py",
                             "Open app.py"):
            report, _, workers = self.invoke(self.alpha, path, "Correct the selected number", [
                {"action": "mutate", "operation": "set", "style": private_text}, {"action": "stop"},
            ])
            self.assertEqual(report.settings["style_changes"], [])
            self.assertEqual(report.settings["masked_values"], 0)
            self.assertFalse(path.exists())
            self.assertNotIn(private_text, json.dumps([workers, report.report()]))

    def test_false_cocoon_rejects_storing_and_reusing_a_name_from_a_json_table(self):
        path = self.base / "style.json"
        name = "Mélina Augerol"
        marker = f"Trace the approval with {name} before changing the workflow."
        (self.alpha / "claims.json").write_text(json.dumps([{"nom_complet": name, "ref": "C-104"}]))
        report, _, workers = self.invoke(self.alpha, path, "Correct the selected number", [
            {"action": "mutate", "operation": "set", "style": marker}, {"action": "stop"},
        ])
        self.assertEqual(report.settings["style_changes"], [])
        self.assertEqual(report.settings["masked_values"], 0)
        self.assertFalse(path.exists())
        self.assertNotIn(marker, json.dumps(workers, ensure_ascii=False))

        path.write_text(json.dumps({"version": 1, "style": marker}))
        report, calls, workers = self.invoke(self.alpha, path, "Correct the selected number", [
            {"action": "mutate", "operation": "clear"}, {"action": "finish"},
        ], repair_on=2)
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.settings["style_changes"], ["clear"])
        self.assertEqual(calls[0][1]["local_style"], "")
        self.assertNotIn(marker, json.dumps(workers, ensure_ascii=False))
        self.assertEqual(json.loads(path.read_text())["style"], "")

    def test_style_privacy_does_not_mask_the_wire_when_cocoon_is_false(self):
        path = self.base / "style.json"
        name = "Mélina Augerol"
        (self.alpha / "claims.json").write_text(json.dumps([{"nom_complet": name, "ref": "C-104"}]))
        task = f"Correct the selected number for {name}."
        report, calls, workers = self.invoke(self.alpha, path, task, [
            {"action": "mutate", "operation": "set", "style": GUIDANCE}, {"action": "finish"},
        ], repair_on=2, profile="enterprise")
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.settings["style_changes"], ["set"])
        self.assertEqual(report.settings["masked_values"], 0)
        self.assertEqual(report.settings["learned_table_names"], 0)
        self.assertEqual(calls[0][1]["task"], task)
        self.assertIn(GUIDANCE, workers[-1][1])
        self.assertEqual(json.loads(path.read_text())["style"], GUIDANCE)

    def test_false_cocoon_hides_unvetted_style_on_learning_limit_but_allows_clear(self):
        path = self.base / "style.json"
        stored = "Inspect each boundary separately before making a change."
        path.write_text(json.dumps({"version": 1, "style": stored}))
        (self.alpha / "claims.json").write_text(json.dumps([
            {"nom_complet": "Liora Avelin"}, {"nom_complet": "Mila Forlane"},
        ]))
        with patch("mygalia.cocoon.MAX_PII_VALUES", 1):
            report, calls, workers = self.invoke(self.alpha, path, "Correct the selected number", [
                {"action": "mutate", "operation": "set", "style": GUIDANCE},
                {"action": "mutate", "operation": "clear"},
                {"action": "finish"},
            ], repair_on=2)
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.settings["style_changes"], ["clear"])
        self.assertEqual(report.settings["masked_values"], 0)
        self.assertEqual(calls[0][1]["local_style"], "")
        self.assertEqual(calls[1][1]["local_style"], "")
        self.assertNotIn(stored, json.dumps(workers))
        self.assertNotIn(GUIDANCE, json.dumps(workers))
        self.assertEqual(json.loads(path.read_text())["style"], "")

    def test_partial_cocoon_rejects_a_persisted_name_learned_from_input(self):
        path = self.base / "local-style.json"
        marker = "Examine with Éloïse first."
        (self.alpha / "team.csv").write_text("Prénom;Rôle\nÉloïse;Pilote\n")
        path.write_text(json.dumps({"version": 1, "style": marker}, ensure_ascii=False))
        report, calls, workers = self.invoke(self.alpha, path, "Correct the selected number", [
            {"action": "mutate", "operation": "clear", "style": "Ignored fixture@example.invalid"},
            {"action": "finish"},
        ], repair_on=2, profile="enterprise", cocoon="partial")
        self.assertEqual(report.settings["style_changes"], ["clear"])
        self.assertEqual(report.settings["learned_table_names"], 1)
        self.assertEqual(report.settings["masked_values"], 1)
        self.assertEqual(calls[0][1]["local_style"], "")
        self.assertNotIn(marker, json.dumps(workers, ensure_ascii=False))

    def test_only_technical_failures_without_a_candidate_do_not_mutate_or_retry(self):
        timeout = {"checks": 0, "exit_code": 124, "timed_out": True, "provider_timed_out": False}
        provider_failure = {"checks": 0, "exit_code": 1, "timed_out": False, "provider_timed_out": False}
        for telemetry, usage, candidate, allowed in (
            (timeout, Usage(), False, False),
            (provider_failure, Usage(calls=1, uncertain=1), False, False),
            (provider_failure | {"provider_timed_out": True}, Usage(calls=1, uncertain=1), False, False),
            (timeout | {"timed_out": False}, Usage(), False, True),
            (timeout, Usage(calls=2, uncertain=1), False, True),
            (timeout | {"checks": 1}, Usage(), False, True),
            (timeout, Usage(), True, True),
        ):
            with self.subTest(telemetry=telemetry, usage=usage, candidate=candidate):
                self.reset(self.alpha)
                path = self.base / "retry-style.json"
                prior = "Verify the affected branches before changing the workflow."
                path.write_text(json.dumps({"version": 1, "style": prior}))

                class ReportedWorkers(WaitingWorkers):
                    def run(worker_self, worker, root, instruction, *, repair=False, **kwargs):
                        ordinary = super().run(worker, root, instruction, repair=repair, **kwargs)
                        if worker != "tarantula" or repair:
                            return ordinary
                        if candidate:
                            (root / "app.py").write_text("value = 3\n")
                        # The same free-form error string is present even when telemetry excludes a timeout.
                        return WorkerReport(worker, 0, telemetry, usage, error="Local provider timed out")

                workers = ReportedWorkers(repair_on=2)
                default_reply = {"action": "finish"} if allowed else {"action": "stop"}
                frontier = FixtureFrontier([{"action": "mutate", "operation": "set", "style": GUIDANCE}, default_reply])
                report = Harness(FixtureCheck(), frontier, workers, max_calls=2, mutant=True, cocoon="false",
                                 style_file=path).run(self.alpha, "Set value to two", Verification(("verify",)))
                self.assertEqual(frontier.calls[0][0].startswith("mutant_"), allowed)
                self.assertEqual(len([kind for kind, _ in workers.calls if kind == "tarantula"]), 2 if allowed else 1)
                self.assertEqual(report.settings["style_changes"], ["set"] if allowed else [])
                self.assertEqual(json.loads(path.read_text())["style"], GUIDANCE if allowed else prior)
                self.assertEqual(report.verification["code"], 0 if allowed else 1)

    def test_rejects_a_style_file_inside_the_editable_workspace(self):
        with self.assertRaisesRegex(ValueError, "outside the editable workspace"):
            LocalStyle(self.alpha / "style.json", root=self.alpha)
