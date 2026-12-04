from contextlib import redirect_stdout
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from mygalia.bancs.campaign import LEDGER, PROJECT, command, estimate, main, plan
from mygalia.cli import parser
from mygalia.draft_plan import prepare_draft_plan
from mygalia.bancs.holdout import load_suite
from mygalia.records_plan import prepare_records_plan
from mygalia.workbook_program import prepare_workbook_program
from mygalia.workspace import Workspace


class PairedCampaignTests(unittest.TestCase):
    def test_fixed_cases_and_caps(self):
        series = plan("paired")
        self.assertEqual([(item.slug, item.cases, item.cap) for item in series], [
            ("code-econome", ("ledger-rounding", "scheduler-units"), Decimal("0.06")),
            ("mail-auto", ("maintenance-reschedule-fr",), Decimal("0.04")),
            ("finance-vorace", ("settlement-cutoff-reconciliation",), Decimal("0.06")),
            ("assurance-vorace", ("claims-intake-priority",), Decimal("0.06")),
            ("xlsx-vorace", ("print-fleet-monthly-close",), Decimal("0.08")),
        ])
        passes, _, _, cap = estimate(series)
        self.assertEqual((passes, cap), (18, Decimal("0.30")))
        with self.assertRaises(ValueError):
            plan("paired", Path("other-suite"))
        with self.assertRaises(ValueError):
            plan("paired", names=["ledger-rounding"])

    def test_cli_preserves_common_arms_and_per_series_limits(self):
        expected = (
            ("code", "econome", 12, 4000, 1200, 7, 120, "qwen3.8-coder390-fable:iq4xs"),
            ("enterprise", "auto", 16, 8000, 4096, 7, 65, None),
            ("enterprise", "vorace", 16, 12000, 4096, 4, 65, None),
            ("enterprise", "vorace", 16, 12000, 4096, 4, 65, None),
            ("enterprise", "vorace", 12, 12000, 4096, 1, 65, None),
        )
        cli = parser()
        for item, limits in zip(plan("paired"), expected, strict=True):
            with self.subTest(series=item.slug):
                args = cli.parse_args(command(item, Path("result.jsonl"), Path("/opt/pi"))[3:])
                self.assertEqual((args.profile, args.strategy, args.frontier_calls, args.frontier_input_bytes,
                                  args.frontier_output_tokens, args.worker_steps, args.worker_timeout,
                                  args.repair_model), limits)
                self.assertEqual((args.pi_calls, args.frontier_only_calls), (args.frontier_calls,) * 2)
                self.assertEqual((args.provider, args.model, args.worker_model),
                                 ("anthropic", "claude-haiku-5-5", "qwen3:8b"))
                self.assertEqual((args.suite_dir, args.repeat, args.usd_cap, args.cocoon),
                                 (item.suite_dir, 1, item.cap, "false"))
                self.assertEqual((args.budget_ledger, args.total_usd_cap), (LEDGER, Decimal("50")))
                self.assertEqual((args.price_in, args.price_out, args.price_cached, args.price_cache_write),
                                 tuple(map(Decimal, ("0.10", "0.50", "0.01", "0.20"))))
                self.assertEqual(args.pi_bin, Path("/opt/pi"))
                self.assertTrue(args.with_pi and args.mutant)

    def test_explicit_scopes_match_sealed_workspaces(self):
        _, *business = plan("paired")
        configurations = (
            ("paired-holdout-01", "maintenance-draft-scope.json", "--draft-plan", prepare_draft_plan),
            ("records-holdout-01", "records-plan.json", "--records-plan", prepare_records_plan),
            ("enterprise-holdout-01", None, "--records-plan", prepare_records_plan),
            ("workbook-holdout-03", "program-scope.json", "--workbook-program", prepare_workbook_program),
        )
        for item, (directory, scope_file, flag, prepare) in zip(business, configurations, strict=True):
            with self.subTest(series=item.slug):
                self.assertEqual(item.suite_dir, PROJECT / "fixtures" / directory)
                self.assertEqual(item.plan_option[0], flag)
                scope = json.loads(item.plan_option[1])
                if scope_file:
                    self.assertEqual(scope, json.loads((item.suite_dir / scope_file).read_text(encoding="utf-8")))
                else:
                    self.assertEqual(scope["prefix_columns"], {"queue_priority": "P"})
                case, = load_suite(item.suite_dir, item.cases)
                workspace = Workspace(item.suite_dir / "tasks" / case.slug / "workspace")
                self.assertIsNotNone(prepare(workspace, scope, case.task))

    def test_preview_uses_no_live_run(self):
        output = StringIO()
        with patch("mygalia.bancs.campaign.run") as run, redirect_stdout(output):
            self.assertEqual(main(["--preset", "paired", "--preview"]), 0)
        run.assert_not_called()
        self.assertIn("18 passages prévus", output.getvalue())
        self.assertIn("plafond par lancement 0.30 USD", output.getvalue())
        self.assertIn("Plafond cumulé 50 USD", output.getvalue())

    def test_records_local_first_changes_only_the_records_arms_in_paired(self):
        baseline = plan("paired")
        series = plan("paired", records_local_first=True)
        self.assertEqual(estimate(series), estimate(baseline))
        for default, selected in zip(baseline, series, strict=True):
            expect = selected.slug in {"finance-vorace", "assurance-vorace"}
            args = command(default, Path("result.jsonl"), Path("/opt/pi"))
            if expect:
                args.append("--records-local-first")
            self.assertEqual(command(selected, Path("result.jsonl"), Path("/opt/pi")), args)
        with self.assertRaisesRegex(ValueError, "requires --preset paired"):
            plan("sealed", records_local_first=True)

    def test_sealed_comparison_uses_two_distinct_suites_and_common_arm_limits(self):
        series = plan("sealed")
        self.assertEqual(estimate(series)[::3], (6, Decimal("0.16")))
        self.assertEqual([item.cases for item in series], [
            ("museum-catalog-publications",), ("shuttle-refund-reconciliation-fr",),
        ])
        self.assertNotEqual(series[0].suite_dir, series[1].suite_dir)
        for item in series:
            args = parser().parse_args(command(item, Path("result.jsonl"), Path("/opt/pi"))[3:])
            self.assertEqual((args.frontier_calls, args.frontier_only_calls, args.pi_calls), (16, 16, 16))
            self.assertEqual((args.frontier_input_bytes, args.frontier_output_tokens, args.strategy),
                             (12000, 4096, "vorace"))
            self.assertIsNone(item.plan_option)
        with self.assertRaises(ValueError):
            plan("sealed", names=["ledger-rounding"])
