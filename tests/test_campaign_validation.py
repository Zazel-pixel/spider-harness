from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mygalia.bancs import campaign
from mygalia.bancs.campaign import command, estimate, plan
from mygalia.cli import parser


class ValidationCampaignTests(unittest.TestCase):
    def test_validation_uses_three_arms_on_two_code_and_three_business_cases(self):
        code, business = plan("validation")
        self.assertEqual(code.cases, ("parcel-routing", "unicode-phrase-index"))
        self.assertEqual(business.cases, ("biz-ledger-reconciliation", "biz-claims-triage", "biz-customer-email"))
        runs, _, _, cap = estimate((code, business))
        self.assertEqual((runs, str(cap)), (15, "0.70"))
        for series in (code, business):
            args = command(series, Path("tests/pilot.jsonl"), Path("/opt/pi"))
            self.assertEqual(args[args.index("--strategy") + 1], "auto")
            self.assertEqual(args[args.index("--profile") + 1], series.profile)
            for option in ("--frontier-calls", "--frontier-only-calls", "--pi-calls"):
                self.assertEqual(args[args.index(option) + 1], "16")
            self.assertIn("--with-pi", args)

    def test_validation_rejects_external_or_unplanned_cases_and_preserves_requested_order(self):
        business, = plan("validation", names=["biz-customer-email", "biz-ledger-reconciliation"])
        self.assertEqual(business.cases, ("biz-customer-email", "biz-ledger-reconciliation"))
        for names in (["biz-customer-email", "biz-customer-email"], ["biz-xlsx-budget"], []):
            with self.subTest(names=names), self.assertRaises(ValueError):
                plan("validation", names=names)
        with self.assertRaises(ValueError):
            plan("validation", Path("external-suite"))


class WorkerModelCampaignTests(unittest.TestCase):
    def test_explicit_worker_model_reaches_both_sub_bench_flags_without_changing_limits(self):
        cases = tuple(SimpleNamespace(slug=name, category=category) for name, category in (
            ("stock-control", "code"), ("calendar", "code"), ("payments", "enterprise"), ("budget", "enterprise-xlsx"),
        ))
        argv = ["--preset", "auto-holdout", "--suite-dir", "cases", "--repeat", "3", "--strategy", "vorace"]
        model = "local/test-model:small"
        with patch.object(campaign, "load_suite", return_value=cases), patch.object(campaign, "run", return_value=0) as run:
            self.assertEqual(campaign.main(argv), 0)
            defaults = run.call_args.args[1]
            self.assertEqual(campaign.main([*argv, "--worker-model", model]), 0)
            preset, explicit = run.call_args.args
        self.assertEqual(preset, "auto-holdout")
        self.assertEqual(estimate(defaults), estimate(explicit))
        runs, _, _, cap = estimate(explicit)
        self.assertEqual((runs, str(cap)), (36, "0.70"))
        for baseline, selected in zip(defaults, explicit, strict=True):
            old_args = command(baseline, Path("result.jsonl"), Path("/opt/pi"))
            new_args = command(selected, Path("result.jsonl"), Path("/opt/pi"))
            forwarded = parser().parse_args(new_args[3:])
            self.assertEqual((forwarded.worker_model, forwarded.repair_model), (model, model))
            for flag in ("--worker-model", "--repair-model"):
                index = old_args.index(flag)
                self.assertEqual(old_args[index + 1], campaign.REPAIR_MODEL)
                old_args[index + 1] = model
            self.assertEqual(new_args, old_args)

    def test_preview_prints_the_override_without_starting_campaign_or_subprocess(self):
        output = StringIO()
        with (redirect_stdout(output), patch.object(campaign, "run") as run,
              patch.object(campaign.subprocess, "Popen") as launch):
            self.assertEqual(campaign.main(["--preset", "validation", "--preview", "--worker-model", "ready:small"]), 0)
        run.assert_not_called()
        launch.assert_not_called()
        self.assertIn("15 passages prévus", output.getvalue())
        self.assertEqual(output.getvalue().count("--worker-model ready:small"), 2)
        self.assertEqual(output.getvalue().count("--repair-model ready:small"), 2)

    def test_empty_model_is_rejected_before_planning(self):
        errors = StringIO()
        with redirect_stderr(errors), patch.object(campaign, "plan") as planned:
            self.assertEqual(campaign.main(["--preset", "validation", "--worker-model", " "]), 2)
        planned.assert_not_called()
        self.assertIn("--worker-model requires a nonempty local Ollama model name", errors.getvalue())
