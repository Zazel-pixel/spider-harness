import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from mygalia.bancs.benchmark import benchmark, compare
from mygalia.models import Usage
from mygalia.sandbox import CommandResult


_ARMS = ("gamma", "frontier", "pi", "pi_worker")


def row(mode, repeat, remote, *, local=0, status="verified", passed=True, capped=False, local_uncertain=0,
        remote_uncertain=0):
    report = {"case": "synthetic", "repeat": repeat, "mode": mode, "status": status, "seconds": 1,
              "oracle_pass": passed, "frontier": {"tokens": remote, "calls": 1, "uncertain": remote_uncertain},
              "workers": [{"usage": {"tokens": local, "calls": 1, "uncertain": local_uncertain}}] if local else []}
    if capped:
        report["native_termination"] = {"limit_reason": "bridge_input_bytes"}
    return report


class PiWorkerBenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.output = Path(self.directory.name) / "results.jsonl"
        self.calls = []
        self.roots = []
        self.case = SimpleNamespace(slug="synthetic", task="Finish the synthetic output.",
                                    sources=lambda: {"work.txt": "initial"}, oracle=lambda: "# fake check\n")
        self.workers = SimpleNamespace(model="fake-qwen", steps=2, timeout=1, repair_model=None, probe_steps=1, paths={})
        frontier = SimpleNamespace(provider="anthropic", model="fake-haiku", usage=Usage(), input_bytes=8000,
                                   output_tokens=800, usd_cap=0, stopped=False)
        sandbox = SimpleNamespace(run=self.verify)
        self.harness = SimpleNamespace(frontier=frontier, workers=self.workers, worker_policy="local", max_calls=2,
                                       sandbox=sandbox, run=self.run_harness)
        self.pi = SimpleNamespace(run=self.run_pi, run_with_worker=self.run_worker, version="test", pi="fake-pi",
                                  calls=2, timeout=1, context=4096)
        self.remote_error = False

    @staticmethod
    def verify(root, *_args, **_kwargs):
        return (CommandResult(1, "AssertionError: incomplete fixture") if (root / "work.txt").read_text() == "initial"
                else CommandResult(0, "complete"))

    def run_arm(self, root, task, mode):
        self.assertEqual(task, self.case.task)
        self.assertEqual((root / "work.txt").read_text(), "initial")
        self.assertNotIn(root, self.roots)
        self.roots.append(root)
        self.calls.append(mode)
        error = self.remote_error and mode == "pi_worker"
        if not error:
            (root / "work.txt").write_text(mode)
        status = "provider_error" if error else "verified"
        data = row(mode, 0, remote=12 if mode == "pi_worker" else 20, local=17 if mode == "pi_worker" else 0,
                   status=status, remote_uncertain=int(error))
        return SimpleNamespace(status=status, report=lambda: data)

    def run_harness(self, root, task, _oracle, *, mode, max_calls):
        return self.run_arm(root, task, mode)

    def run_pi(self, root, task, _oracle, initial):
        self.assertEqual(initial.code, 1)
        return self.run_arm(root, task, "pi")

    def run_worker(self, root, task, _oracle, initial, workers):
        self.assertEqual(initial.code, 1)
        self.assertIs(workers, self.workers)
        return self.run_arm(root, task, "pi_worker")

    def test_four_arms_rotate_and_run_in_fresh_workspaces(self):
        report = benchmark(self.harness, [self.case], 4, self.output, lambda _: None, pi=self.pi, pi_worker=True)
        self.assertEqual(self.calls, [mode for offset in range(4) for mode in _ARMS[offset:] + _ARMS[:offset]])
        self.assertTrue(report["all_planned_runs_recorded"])
        self.assertEqual(report["arms"]["pi_worker"]["local_worker_tokens"], 68)
        self.assertEqual(report["arms"]["pi_worker"]["frontier_tokens"], 48)
        self.assertEqual(report["arms"]["pi"]["local_worker_tokens"], 0)
        paired = report["pi_worker_vs_pi"]
        self.assertEqual(paired["both"], 4)
        self.assertEqual(paired["paired_supervision_tokens"], {"pi_worker": 48, "pi": 80})
        self.assertEqual(paired["paired_total_tokens"], {"pi_worker": 116, "pi": 80})
        self.assertAlmostEqual(paired["total_token_saving"], -0.45)
        comparison = report["gamma_vs_pi_worker"]
        self.assertEqual(comparison["both"], 4)
        self.assertEqual(comparison["paired_total_tokens"], {"gamma": 80, "pi_worker": 116})
        self.assertAlmostEqual(comparison["total_token_saving"], 1 - 80 / 116)
        self.assertEqual(report["configuration"]["pi_worker"]["worker_model"], "fake-qwen")

    def test_pi_worker_provider_error_stops_later_remote_requests(self):
        self.remote_error = True
        report = benchmark(self.harness, [self.case], 2, self.output, lambda _: None, pi=self.pi, pi_worker=True)
        self.assertEqual(self.calls, list(_ARMS))
        self.assertTrue(self.harness.frontier.stopped)
        self.assertFalse(report["all_planned_runs_recorded"])
        self.assertEqual(report["arms"]["pi_worker"]["usage_uncertain"], 1)
        worker_record = json.loads(self.output.read_text().splitlines()[-2])
        self.assertEqual(worker_record["mode"], "pi_worker")
        self.assertEqual(worker_record["status"], "provider_error")

    def test_rejects_missing_pi_or_disabled_workers_before_opening_results(self):
        for pi, policy in ((None, "local"), (self.pi, "none")):
            with self.subTest(policy=policy):
                self.harness.worker_policy = policy
                with self.assertRaisesRegex(ValueError, "requires Pi and the local worker policy"):
                    benchmark(self.harness, [self.case], 1, self.output, lambda _: None, pi=pi, pi_worker=True)
                self.assertFalse(self.output.exists())
        self.assertEqual(self.calls, [])

    def test_paired_quality_separates_caps_and_incomplete_local_usage(self):
        pairs = [row(mode, repeat, 80) for mode in ("gamma", "frontier") for repeat in range(1, 4)]
        pairs.extend((row("pi", 1, 100), row("pi_worker", 1, 80, local=50, local_uncertain=1),
                      row("pi", 2, 100, status="stopped", passed=False), row("pi_worker", 2, 90, local=40),
                      row("pi", 3, 60, capped=True), row("pi_worker", 3, 50, capped=True)))
        report = compare(pairs, 3, _ARMS)
        paired = report["pi_worker_vs_pi"]
        self.assertEqual({key: paired[key] for key in ("pi_worker_only", "pi_only", "both", "neither")},
                         {"pi_worker_only": 1, "pi_only": 0, "both": 1, "neither": 0})
        self.assertEqual(paired["comparable_pairs"], 2)
        self.assertEqual(paired["bridge_input_limited"], 1)
        self.assertEqual(paired["bridge_input_limited_by_arm"], {"pi_worker": 1, "pi": 1})
        self.assertAlmostEqual(paired["supervision_token_saving"], 0.2)
        self.assertIsNone(paired["total_token_saving"])
        self.assertFalse(paired["total_tokens_complete"])
        comparison = report["gamma_vs_pi_worker"]
        self.assertEqual(comparison["both"], 2)
        self.assertEqual(comparison["bridge_input_limited_by_arm"], {"gamma": 0, "pi_worker": 1})
        self.assertEqual(comparison["paired_supervision_tokens"], {"gamma": 160, "pi_worker": 170})
        self.assertIsNone(comparison["total_token_saving"])
