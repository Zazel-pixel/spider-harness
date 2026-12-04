from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mygalia.bancs.benchmark import benchmark, compare
from mygalia.bancs.campaign import ARMS, Result, Series, command, economy_band, estimate, inspect_result, write_report
from mygalia.models import Usage
from mygalia.sandbox import CommandResult


def run_row(case, mode, tokens, *, local=0, local_uncertain=0, oracle=True, status="verified", pi_limit=False, repeat=1):
    return {
        "case": case, "mode": mode, "repeat": repeat, "seconds": 3.0, "status": status, "oracle_pass": oracle,
        "frontier": {"tokens": tokens, "uncertain": 0, "calls": 1},
        "workers": [{"usage": {"tokens": local, "uncertain": local_uncertain}}] if local or local_uncertain else [],
        "native_termination": {"limit_reason": "bridge_input_bytes"} if pi_limit else None,
    }


class CampaignAuditTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.series = tuple(Series(slug, title, profile, (slug,), Decimal("0.10"))
                            for slug, title, profile in (("script", "Code", "code"),
                                                         ("settlement", "Finance", "enterprise"),
                                                         ("triage", "Assurance", "enterprise")))

    def result(self, item, rows, *, unfinished=False):
        path = self.root / f"{item.slug}.jsonl"
        payload = "".join(json.dumps(row) + "\n" for row in rows)
        if unfinished:
            payload += "{\"case\":"
        else:
            planned = set(item.expected_pairs())
            payload += json.dumps({"summary": compare(rows, len(planned), ARMS, planned_pairs=planned)}) + "\n"
        path.write_text(payload, encoding="utf-8")
        code = 130 if unfinished else 0
        count, summary, complete = inspect_result(path, item, code)
        return Result("10:00", "10:01", code, count, summary, complete, None)

    def render(self, results, preset="paired", series=None):
        write_report(self.root, preset, self.series if series is None else series, results, "10:00", None)
        return (self.root / "campaign.md").read_text(encoding="utf-8")

    def test_quality_failures_and_uncertain_local_usage_stay_visible_for_every_domain(self):
        code, finance, assurance = self.series
        results = {
            code.slug: self.result(code, [run_row(code.slug, "gamma", 20, local=30),
                                          run_row(code.slug, "frontier", 100),
                                          run_row(code.slug, "pi", 110, status="budget")]),
            finance.slug: self.result(finance, [run_row(finance.slug, "gamma", 5, local=10, local_uncertain=1),
                                                run_row(finance.slug, "frontier", 100), run_row(finance.slug, "pi", 100)]),
            assurance.slug: self.result(assurance, [run_row(assurance.slug, "gamma", 900, local=50, oracle=False),
                                                    run_row(assurance.slug, "frontier", 100),
                                                    run_row(assurance.slug, "pi", 20, oracle=False, pi_limit=True)]),
        }

        report = self.render(results)

        self.assertIn("## Résultat apparié", report)
        self.assertIn("| Code · `script` | Clôturé · 20 / 50 | Clôturé · 100 / 100 | Oracle vert sans clôture · 110 / 110 "
                      "| +80.0% | +50.0% |", report)
        self.assertIn("| Finance · `settlement` | Clôturé · 5 / 15+? | Clôturé · 100 / 100 | Clôturé · 100 / 100 "
                      "| +95.0% | — |", report)
        self.assertIn("| Assurance · `triage` | Oracle rouge · 900 / 950 | Clôturé · 100 / 100 "
                      "| Oracle rouge (limite d’entrée Pi) · 20 / 20 | — | — |", report)
        self.assertIn("sur tous les passages journalisés, échecs compris. Gamma 925 / 1015+?", report)
        self.assertIn("2/3 clôtures communes avec décompte Haiku", report)
        self.assertIn("Économie de jetons Haiku indéterminée. Économie tous modèles indéterminée.", report)
        self.assertIn("face à Pi indéterminée sur les 2/3 cas comparables", report)
        self.assertIn("non démontrée en jetons Haiku et non démontrée tous modèles compris", report)

    def test_complete_comparison_audits_the_weighted_target_and_strict_quality_win(self):
        series = self.series[:2]
        results = {}
        for item, gamma_tokens, pi_status in zip(series, (20, 30), ("verified", "budget"), strict=True):
            denominator = 100 if item.profile == "code" else 300
            rows = [run_row(item.slug, "gamma", gamma_tokens, local=40), run_row(item.slug, "frontier", denominator),
                    run_row(item.slug, "pi", denominator, status=pi_status)]
            results[item.slug] = self.result(item, rows)

        report = self.render(results, preset="sealed", series=series)

        self.assertIn("économie de jetons Haiku +87.5% pondérée, +85.0% en médiane", report)
        self.assertIn("Économie de jetons Haiku entre 80 % et 90 %. Économie tous modèles sous 80 %.", report)
        self.assertIn("face à Pi supérieure sur les 2/2 cas comparables", report)
        self.assertIn("démontrée en jetons Haiku et non démontrée tous modèles compris", report)
        self.assertEqual([economy_band(value) for value in (None, .7999, .8, .9, .9001)],
                         ["indéterminée", "sous 80 %", "entre 80 % et 90 %", "entre 80 % et 90 %", "au-delà de 90 %"])

    def test_truncated_series_keeps_measured_rows_without_claiming_campaign_success(self):
        code, *_ = self.series
        result = self.result(code, [run_row(code.slug, "gamma", 20)], unfinished=True)

        report = self.render({code.slug: result})

        self.assertNotIn("## Résultat apparié", report)
        self.assertIn("| Code · `script` | Clôturé · 20 / 20 | Absent | Absent | — | — |", report)
        self.assertIn("| Finance · `settlement` | Absent | Absent | Absent | — | — |", report)
        self.assertIn("0/3 clôtures communes avec décompte Haiku", report)
        self.assertIn("non démontrée en jetons Haiku", report)

    def test_quality_parity_can_satisfy_the_economy_target(self):
        code = self.series[0]
        result = self.result(code, [run_row(code.slug, "gamma", 10, local=5),
                                    run_row(code.slug, "frontier", 100), run_row(code.slug, "pi", 70)])
        report = self.render({code.slug: result}, series=(code,))
        self.assertIn("face à Pi égale sur les 1/1 cas comparables", report)
        self.assertIn("clôtures Gamma 1, Pi 1, communes 1", report)
        self.assertIn("démontrée en jetons Haiku et démontrée tous modèles compris", report)

    def test_equal_failures_do_not_support_a_quality_verdict(self):
        code = self.series[0]
        rows = [run_row(code.slug, mode, 20, oracle=False, status="stopped") for mode in ARMS]
        result = self.result(code, rows)

        report = self.render({code.slug: result}, series=(code,))

        self.assertIn("face à Pi indéterminée sur les 1/1 cas comparables", report)
        self.assertIn("clôtures Gamma 0, Pi 0, communes 0", report)

    def test_external_campaign_counts_each_repeat_and_keeps_the_same_spend_cap(self):
        case = self.series[0]
        item = replace(case, repeats=3)
        invocation = command(item, Path("results/audit.jsonl"), Path("fake-pi"))
        self.assertEqual(invocation[invocation.index("--repeat") + 1], "3")
        self.assertEqual(estimate((item,)), (9, Decimal(".015"), Decimal(".045"), case.cap))
        rows = [run_row(case.slug, arm, 10 if arm == "gamma" else 60, repeat=repeat)
                for repeat in range(1, 4) for arm in ARMS]
        incomplete = self.result(item, rows[:-1])
        report = self.render({item.slug: incomplete}, preset="auto-holdout", series=(item,))
        self.assertFalse(incomplete.complete)
        self.assertIn("essai 3/3", report)
        self.assertIn("8/9 passages journalisés", report)
        self.assertNotIn("## Résultat apparié", report)

        complete = self.result(item, rows)
        report = self.render({item.slug: complete}, preset="auto-holdout", series=(item,))
        self.assertTrue(complete.complete)
        self.assertIn("9/9 passages journalisés", report)
        self.assertIn("| Gamma | 3/3 | 3/3 |", report)
        self.assertIn("3/3 clôtures communes avec décompte Haiku", report)

    def test_benchmark_rotates_all_three_arms_for_each_case_in_a_three_case_series(self):
        def fake_run(_root, _task, _check, _initial=None, *, mode="pi", max_calls=None):
            output = {"mode": mode, "status": "stopped", "workers": [], "frontier": usage.report()}
            return SimpleNamespace(status="stopped", report=lambda: output)

        usage = Usage()
        frontier = SimpleNamespace(stopped=False, provider="ollama", model="test", usage=usage, input_bytes=8000,
                                   output_tokens=800, usd_cap=0)
        workers = SimpleNamespace(model="test", steps=1, timeout=1, repair_model=None, probe_steps=1, paths={})
        harness = SimpleNamespace(frontier=frontier, run=fake_run, workers=workers, max_calls=2, sandbox=None)
        pi = SimpleNamespace(run=fake_run, version="test", pi="test", calls=2, timeout=1, context=4096)
        oracle = SimpleNamespace(run=lambda *_: CommandResult(1, "AssertionError"))
        cases = tuple(SimpleNamespace(slug=item.slug, task="Prepare the deliverable.") for item in self.series)
        path = self.root / "rotation.jsonl"
        with patch("mygalia.bancs.benchmark.setup", return_value=(self.root, oracle)):
            report = benchmark(harness, cases, 3, path, lambda _: None, pi=pi)
        self.assertEqual(report["expected_per_arm"], 9)
        rows = [json.loads(line) for line in path.read_text().splitlines()[:-1]]
        for case in cases:
            orders = [tuple(row["mode"] for row in rows if row["case"] == case.slug and row["repeat"] == repeat)
                      for repeat in range(1, 4)]
            self.assertEqual(set(orders), {ARMS[index:] + ARMS[:index] for index in range(3)})


if __name__ == "__main__":
    unittest.main()
