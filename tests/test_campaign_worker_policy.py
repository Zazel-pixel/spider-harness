from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mygalia.bancs import campaign
from mygalia.cli import parser


class WorkerPolicyCampaignTests(unittest.TestCase):
    def test_only_none_adds_a_sub_bench_argument(self):
        args = ["--preset", "paired", "--repeat", "2", "--records-local-first"]
        with patch.object(campaign, "run", return_value=0) as run:
            self.assertEqual(campaign.main(args), 0)
            preset, default = run.call_args.args
            self.assertEqual(campaign.main([*args, "--worker", "local"]), 0)
            self.assertEqual(run.call_args.args, (preset, default))
            self.assertEqual(campaign.main([*args, "--worker", "none"]), 0)
            preset, ablated = run.call_args.args

        self.assertEqual(preset, "paired")
        self.assertEqual(campaign.estimate(ablated), campaign.estimate(default))
        for baseline, candidate in zip(default, ablated, strict=True):
            self.assertEqual(candidate, replace(baseline, worker="none"))
            old = campaign.command(baseline, Path("result.jsonl"), Path("/opt/pi"))
            new = campaign.command(candidate, Path("result.jsonl"), Path("/opt/pi"))
            self.assertNotIn("--worker", old)
            self.assertEqual(new, [*old, "--worker", "none"])
            self.assertEqual(parser().parse_args(old[3:]).worker, "local")
            self.assertEqual(parser().parse_args(new[3:]).worker, "none")

    def test_preview_remains_offline_with_none(self):
        output = StringIO()
        with (redirect_stdout(output), patch.object(campaign, "run") as run,
              patch.object(campaign.subprocess, "Popen") as launch):
            self.assertEqual(campaign.main(["--preset", "validation", "--worker", "none", "--preview"]), 0)
        run.assert_not_called()
        launch.assert_not_called()
        self.assertIn("15 passages prévus", output.getvalue())
        self.assertEqual(output.getvalue().count("--worker none"), 2)

    def test_ablation_provenance_survives_an_incomplete_series(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            launcher = root / "pi"
            launcher.write_text("fake launcher", encoding="utf-8")
            first = campaign.plan("diagnostic")[0]
            series = (replace(first, worker="none", records_local_first=True),)
            with (patch.object(campaign, "PROJECT", root), patch.object(campaign, "checked_pi", return_value=launcher),
                  patch.object(campaign.os, "environ") as environment, patch.object(campaign.os, "umask"),
                  patch.object(campaign, "run_series", return_value=130),
                  redirect_stdout(StringIO()), redirect_stderr(StringIO())):
                environment.get.return_value = True
                self.assertEqual(campaign.run("diagnostic", series), 130)

            directory, = (root / "results").glob("campaign-diagnostic-*")
            provenance = json.loads((directory / "provenance.json").read_text(encoding="utf-8"))
            self.assertEqual(provenance["series"][first.slug]["worker_policy"], "none")
            self.assertEqual(provenance["records_local_first"], [])
            report = (directory / "campaign.md").read_text(encoding="utf-8")
            self.assertIn("Mode Gamma `--worker none`", report)
            self.assertIn("campagne inachevée", report)
            self.assertIn("(provenance.json)", report)
            self.assertNotIn("Génération locale en premier", report)
