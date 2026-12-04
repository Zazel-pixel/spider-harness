import csv
from email import policy as email_policy
from email.parser import BytesParser
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mygalia import records_plan, records_runtime
from mygalia.bancs.benchmark import benchmark
from mygalia.cocoon import CocoonRedactor
from mygalia.harness import (
    Harness, RECORDS_DRAFT_REVIEW_SYSTEM, RECORDS_EXECUTED_PROGRAM_GUIDANCE, RECORDS_PLAN_REVIEW_SYSTEM,
    RECORDS_PROGRAM_SYSTEM, Verification, _program_retry_records_request, compact_records_review,
    fit_records_execution, fit_wide_review,
)
from mygalia.modes import LocalStyle
from mygalia.models import Usage
from mygalia.records_plan import apply_records_plan, parse_records_plan_scope
from mygalia.records_settlement import settlement_result
from mygalia.sandbox import CommandResult, Sandbox
from mygalia.workers import WorkerReport
from mygalia.workspace import Workspace
from test_records_payout import _SCOPE as PAYOUT_SCOPE, change, item, term


_ADDRESS = "team@example.org"
_LOCAL_ROW = "unshared-source-column-value"
_EXPECTED = "case_id,queue_priority\nA,P2\n"
_REVIEW_REPAIR = json.dumps({"action": "repair", "summary": "The policy requires a queue label.",
                             "path": "queue.csv", "quote": _EXPECTED.strip()})
_SCOPE = parse_records_plan_scope(json.dumps({
    "inputs": ["records.csv"], "policies": ["policy.md"],
    "csv": "queue.csv", "json": "summary.json", "prefix_columns": {"queue_priority": "P"},
}))


class FixtureOracle:
    def run(self, root, *_args, **_kwargs):
        complete = ((root / "queue.csv").read_text() == _EXPECTED
                    and json.loads((root / "summary.json").read_text()) == {"count": 1})
        return CommandResult(int(not complete), "Output pair independently checked")


class FixtureWorkers:
    def __init__(self):
        self.calls = []

    def run(self, kind, root, _instruction, **_kwargs):
        self.calls.append(kind)
        if kind == "tarantula":
            (root / "queue.csv").write_text(_EXPECTED)
            (root / "summary.json").write_text('{"count":1}\n')
        return WorkerReport(kind, 0, {"files": ["policy.md"]} if kind == "spider" else {}, Usage())


class FixtureFrontier:
    input_bytes = 8000

    def __init__(self, respond):
        self.usage = Usage()
        self.respond = respond
        self.calls = []
        self.systems = []
        self.options = []

    def call(self, system, prompt, *, phase, **kwargs):
        self.usage.calls += 1
        self.calls.append((phase, prompt))
        self.systems.append(system)
        self.options.append(kwargs)
        return self.respond(phase, prompt)


class RecordsPlanWorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / "records.csv").write_text(f"case_id,team,reference\nA,{_ADDRESS},{_LOCAL_ROW}\n")
        (self.root / "policy.md").write_text(f"Select the row assigned to {_ADDRESS} and return priority P2.\n")
        (self.root / "queue.csv").write_text("case_id,queue_priority\n")
        (self.root / "summary.json").write_text("{}\n")
        self.before = (self.root / "records.csv").read_bytes()

    def test_paired_benchmark_supplies_the_same_operator_scope_to_all_arms(self):
        requests = {}
        case = SimpleNamespace(slug="allocation", task="Allocate the available units.")
        scope_path = Path(__file__).resolve().parents[1] / "fixtures/paired-holdout-01/dispatch-allocation-scope.json"
        scope = parse_records_plan_scope(scope_path.read_text(encoding="utf-8"))
        usage = Usage()

        def capture(_root, task, _oracle, _initial=None, *, mode="pi", max_calls=None):
            requests[mode] = task
            row = {"mode": mode, "status": "verified", "workers": [], "frontier": usage.report()}
            return SimpleNamespace(status="verified", report=lambda: row)

        frontier = SimpleNamespace(stopped=False, provider="ollama", model="test", usage=usage, input_bytes=8000,
                                   output_tokens=800, usd_cap=0)
        workers = SimpleNamespace(model="test", steps=1, timeout=1, repair_model=None, probe_steps=1, paths={})
        harness = SimpleNamespace(frontier=frontier, records_plan=scope, run=capture, workers=workers, max_calls=2,
                                  sandbox=None)
        pi = SimpleNamespace(run=capture, version="test", pi="test", calls=2, timeout=1, context=4096)
        oracle = SimpleNamespace(run=lambda *_: CommandResult(1, "AssertionError"))
        with patch("mygalia.bancs.benchmark.setup", return_value=(self.root, oracle)):
            report = benchmark(harness, (case,), 1, self.root / "bench.jsonl", lambda _: None, pi=pi)
        self.assertEqual(set(requests), {"gamma", "frontier", "pi"})
        self.assertEqual(len(set(requests.values())), 1)
        self.assertEqual(json.loads(requests["gamma"].rsplit("\n", 1)[-1]), scope)
        self.assertTrue(report["configuration"]["records_allocation"]["shared_with_all_arms"])

        payout_scope = scope_path.parents[1] / "challenge-suite-01" / "claims-payout-scope.json"
        harness.records_plan = json.loads(payout_scope.read_text(encoding="utf-8"))
        with patch("mygalia.bancs.benchmark.setup", return_value=(self.root, oracle)):
            report = benchmark(harness, (case,), 1, self.root / "payout-bench.jsonl", lambda _: None, pi=pi)
        self.assertEqual(len(set(requests.values())), 1)
        self.assertEqual(json.loads(requests["gamma"].rsplit("\n", 1)[-1]), harness.records_plan)
        self.assertTrue(report["configuration"]["records_payout"]["shared_with_all_arms"])

        (self.root / "draft.txt").write_text("Draft not created.\n")
        harness.records_plan = None
        harness.draft_plan = {
            "inputs": ["policy.md"], "draft": "draft.txt", "headers": ["Subject"], "sections": ["selection"],
            "fixed_sections": {"selection": {"source": "policy.md", "starts_with": "Select "}},
            "oracle_assertions": {"Private schedule diagnostic": "schedule"},
        }
        with patch("mygalia.bancs.benchmark.setup", return_value=(self.root, oracle)):
            report = benchmark(harness, (case,), 1, self.root / "draft-bench.jsonl", lambda _: None, pi=pi)
        self.assertEqual(len(set(requests.values())), 1)
        self.assertIn("Insert the matching source line verbatim", requests["gamma"])
        shared_draft = json.loads(requests["gamma"].rsplit("\n", 1)[-1])
        self.assertEqual(shared_draft, {key: value for key, value in harness.draft_plan.items()
                                       if key != "oracle_assertions"})
        self.assertNotIn("Private schedule diagnostic", requests["gamma"])
        self.assertTrue(report["configuration"]["draft_fixed_sections"]["shared_with_all_arms"])
        self.assertTrue(report["configuration"]["draft_oracle_assertions"])
        self.assertNotIn("Private schedule diagnostic", json.dumps(report))

        harness.draft_plan = None
        budget_scope = scope_path.parents[1] / "challenge-suite-01" / "department-budget-scope.json"
        harness.workbook_program = json.loads(budget_scope.read_text(encoding="utf-8"))
        with patch("mygalia.bancs.benchmark.setup", return_value=(self.root, oracle)):
            report = benchmark(harness, (case,), 1, self.root / "workbook-bench.jsonl", lambda _: None, pi=pi)
        self.assertEqual(len(set(requests.values())), 1)
        self.assertEqual(json.loads(requests["gamma"].rsplit("\n", 1)[-1]), harness.workbook_program)
        self.assertTrue(report["configuration"]["workbook_reconciliation"]["shared_with_all_arms"])

    def test_scoped_plan_and_review_finish_in_two_calls_without_transmitting_input_rows(self):
        def respond(phase, prompt):
            self.assertNotIn(_LOCAL_ROW, prompt)
            self.assertNotIn(_ADDRESS, prompt)
            self.assertNotIn("synthetic-secret-value", prompt)
            if phase == "records_plan":
                alias = next(word for word in prompt.split() if word.startswith("__COCOON_"))
                return "target = " + repr(alias) + "\nresult = {}"
            self.assertIn("verified together", prompt)
            return '{"action":"finish"}'

        def compute(_sandbox, source, inputs):
            self.assertIn(repr(_ADDRESS), source)
            self.assertEqual(inputs["records.csv"][0]["reference"], _LOCAL_ROW)
            result = {"rows": [{"case_id": "A", "queue_priority": 2}], "summary": {"count": 1}}
            return CommandResult(0, json.dumps(result))

        frontier, workers = FixtureFrontier(respond), FixtureWorkers()
        harness = Harness(FixtureOracle(), frontier, workers, max_calls=2, profile="enterprise",
                          vorace=True, cocoon="full", records_plan=_SCOPE)
        with patch("mygalia.harness.run_records_program", side_effect=compute) as runtime:
            result = harness.run(self.root, 'Build the intake queue and summary. password="synthetic-secret-value"',
                                 Verification(("check",)))

        self.assertEqual((result.status, result.settings["records_plan"]), ("verified", "verified"))
        self.assertEqual([phase for phase, _ in frontier.calls], ["records_plan", "final_review"])
        self.assertEqual(result.frontier["calls"], 2)
        self.assertEqual(workers.calls, ["spider"])
        runtime.assert_called_once()
        self.assertEqual((self.root / "records.csv").read_bytes(), self.before)
        with (self.root / "queue.csv").open(newline="") as queue:
            self.assertEqual(list(csv.DictReader(queue))[0]["queue_priority"], "P2")

    def test_local_first_reserves_one_supervisor_call_and_keeps_source_local(self):
        private_source = "private_local_marker = 1\nresult = {}"
        guidance = "Compare revision ranks numerically before checking the status."

        class LocalWorkers(FixtureWorkers):
            def records_program_chat(self, _system, prompt, *, usage, **_kwargs):
                if _LOCAL_ROW in prompt:
                    raise AssertionError("Raw records reached program generation")
                if guidance not in prompt:
                    raise AssertionError("The stored style did not reach local program generation")
                usage.calls += 1
                usage.input += 120
                usage.output += 32
                return json.dumps({"program": private_source})

        def respond(phase, prompt):
            self.assertEqual(phase, "final_review")
            self.assertNotIn("private_local_marker", prompt)
            self.assertNotIn("executed_program", json.loads(prompt))
            self.assertNotIn(_LOCAL_ROW, prompt)
            self.assertNotIn(guidance, prompt)
            self.assertIn("verified together", prompt)
            return '{"action":"finish"}'

        verdict = {"rows": [["A", 2]], "summary": {"count": 1}}
        frontier, workers = FixtureFrontier(respond), LocalWorkers()
        with TemporaryDirectory() as state:
            path = Path(state) / "style.json"
            path.write_text(json.dumps({"version": 1, "style": guidance}))
            harness = Harness(FixtureOracle(), frontier, workers, max_calls=1, profile="enterprise",
                              vorace=True, cocoon="false", records_plan=_SCOPE, records_local_first=True,
                              mutant=True, style_file=path)
            with patch("mygalia.harness.run_records_program", return_value=CommandResult(0, json.dumps(verdict))):
                result = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))
        self.assertEqual(result.status, "verified")
        self.assertEqual(result.settings["records_plan_source"], "local")
        self.assertEqual(workers.calls, ["spider"])
        self.assertEqual(result.frontier["calls"], 1)
        self.assertEqual(len(result.workers), 2)
        self.assertEqual(result.workers[-1]["usage"]["tokens"], 152)
        self.assertTrue(result.workers[-1]["records_plan"]["oracle_called"])

    def test_local_retry_drops_style_only_when_it_displaces_a_safe_prior(self):
        class Oracle(FixtureOracle):
            def run(self, *args, **kwargs):
                outcome = super().run(*args, **kwargs)
                return CommandResult(1, "AssertionError: queue_priority") if outcome.code else outcome

        system = RECORDS_PROGRAM_SYSTEM
        feedback = "Public check failed: queue_priority."
        task = "Build the intake queue and summary."
        guidance = ("Compare numeric revisions and dates before applying the eligibility decision. " * 8).strip()
        base_prior = "result = {'rows': [['A', 1]], 'summary': {'count': 1}}  # " + "x" * 900
        corrected = "result = {'rows': [['A', 2]], 'summary': {'count': 1}}"
        harness = Harness(Oracle(), FixtureFrontier(None), FixtureWorkers(), max_calls=2, profile="enterprise")
        verify = Verification(("check",), public_assertions=("queue_priority",))

        for scenario in ("tight", "roomy", "private"):
            with self.subTest(scenario=scenario):
                (self.root / "queue.csv").write_text("case_id,queue_priority\n")
                (self.root / "summary.json").write_text("{}\n")
                workspace = Workspace(self.root)
                prepared = records_plan.prepare_records_plan(workspace, _SCOPE, task)
                prior = base_prior + (" Contact " + _ADDRESS if scenario == "private" else "")
                masker = CocoonRedactor()
                style = LocalStyle(root=self.root, masker=masker)
                style.update("set", guidance)
                reference = _program_retry_records_request(
                    system, prepared.prompt, feedback, base_prior, input_bytes=12_000,
                    root=self.root, masker=CocoonRedactor(),
                )
                self.assertEqual(reference[2], "full")
                input_limit = len((reference[0] + reference[1]).encode())
                if scenario == "roomy":
                    input_limit += len(style.guide("").encode())
                calls, attempts = [], []

                def chat(request_system, prompt, *, usage, **_kwargs):
                    self.assertLessEqual(len((request_system + prompt).encode()), input_limit)
                    self.assertNotIn(_LOCAL_ROW, prompt)
                    self.assertNotIn(_ADDRESS, prompt)
                    usage.calls += 1
                    calls.append(prompt)
                    if len(calls) == 1:
                        self.assertIn(guidance, prompt)
                        return prior
                    self.assertEqual(scenario == "roomy", guidance in prompt)
                    self.assertIn(feedback, prompt)
                    evidence = prompt.split("Prior candidate (untrusted code):\n", 1)[1]
                    self.assertEqual(json.loads(evidence), {"program": base_prior})
                    self.assertEqual(json.loads((self.root / "summary.json").read_text()), {})
                    return corrected

                def compute(_sandbox, source, inputs):
                    self.assertEqual(inputs["records.csv"][0]["reference"], _LOCAL_ROW)
                    priority = 2 if source == corrected else 1
                    return CommandResult(0, json.dumps({"rows": [["A", priority]], "summary": {"count": 1}}))

                workers = SimpleNamespace(records_program_chat=chat, context=input_limit + 800, steps=2)
                with patch("mygalia.harness.run_records_program", side_effect=compute):
                    verified = harness._try_local_records_plan(
                        workspace, prepared, verify, workers, attempts,
                        policy=SimpleNamespace(mask_worker=True), masker=masker, vorace=True, style=style,
                    )
                self.assertEqual(verified, scenario != "private")
                self.assertEqual(len(calls), 1 if scenario == "private" else 2)
                self.assertEqual(attempts[0]["records_plan"]["oracle_exit"], 1)
                if verified:
                    retry = attempts[1]["records_plan"]
                    self.assertEqual(retry["prior_candidate_mode"], "full")
                    self.assertEqual(retry["oracle_exit"], 0)
                    self.assertEqual(retry.get("retry_without_style", False), scenario == "tight")
                else:
                    self.assertEqual((self.root / "queue.csv").read_text(), "case_id,queue_priority\n")
                self.assertEqual((self.root / "records.csv").read_bytes(), self.before)

    def test_declared_allocation_writes_the_pair_and_uses_only_the_supervisor_review(self):
        source = self.root / "records.csv"
        source.write_text("job,version,observed,pool,need,state,class,reference\n"
                          "A,1,09:00,N,4,open,urgent,private-record-marker\n"
                          "A,2,12:00,N,9,open,urgent,private-record-marker\n"
                          "B,1,10:00,N,2,open,normal,private-record-marker\n")
        (self.root / "capacity.json").write_text('[{"pool":"N","budget":3},{"pool":"unused","budget":8}]')
        (self.root / "queue.csv").write_text("item,requested,allocated,remainder\n")
        expected_queue = "item,requested,allocated,remainder\nA,4,3,1\nB,2,0,2\n"
        expected_summary = {"as_of": "11:00", "total": 3, "pending": [],
                            "pools": {"N": {"granted": 3, "shortfall": 3},
                                      "unused": {"granted": 0, "shortfall": 0}}}
        scope = {
            "inputs": ["records.csv", "capacity.json"], "policies": ["policy.md"],
            "csv": "queue.csv", "json": "summary.json",
            "allocation": {
                "records": "records.csv", "capacities": "capacity.json", "cutoff": "11:00",
                "fields": {"id": "job", "revision": "version", "known": "observed", "group": "pool",
                           "quantity": "need", "priority": "class", "status": "state",
                           "capacity_group": "pool", "capacity": "budget"},
                "eligible_status": "open", "priorities": ["urgent", "normal"],
                "columns": {"item": "id", "requested": "quantity", "allocated": "granted", "remainder": "shortfall"},
                "summary": {"cutoff": "as_of", "total_granted": "total", "conflicts": "pending", "groups": "pools"},
            },
        }

        class Oracle:
            def run(self, root, *_args, **_kwargs):
                matches = ((root / "queue.csv").read_text() == expected_queue
                           and json.loads((root / "summary.json").read_text()) == expected_summary)
                return CommandResult(int(not matches), "Pair checked")

        def respond(phase, prompt):
            self.assertEqual(phase, "final_review")
            self.assertIn("declared allocation and verified together", prompt)
            self.assertIn("A,4,3,1", prompt)
            self.assertNotIn("private-record-marker", prompt)
            return '{"action":"finish"}'

        frontier, workers = FixtureFrontier(respond), FixtureWorkers()
        harness = Harness(Oracle(), frontier, workers, max_calls=1, profile="enterprise",
                          vorace=True, cocoon="false", records_plan=scope, worker_policy="none")
        with patch("mygalia.harness.run_records_program", side_effect=AssertionError("No generated program needed")):
            report = harness.run(self.root, "Allocate capacity to the open records in the stated order.", Verification(("check",)))
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.settings["records_plan_source"], "allocation")
        self.assertEqual([phase for phase, _ in frontier.calls], ["final_review"])
        self.assertTrue(report.workers[-1]["records_plan"]["oracle_called"])
        self.assertEqual(report.workers[-1]["usage"]["tokens"], 0)
        self.assertEqual(workers.calls, ["spider"])

        for padding, cocoon in ((0, "false"), (9000, "false"), (0, "full")):
            with self.subTest(padding=padding, cocoon=cocoon):
                (self.root / "queue.csv").write_text("item,requested,allocated,remainder\n")
                (self.root / "summary.json").write_text("{}\n")
                capacity = json.dumps([{"pool": "N", "budget": 3, "contact": _ADDRESS}, {"pool": "unused", "budget": 8}])
                (self.root / "capacity.json").write_text(capacity + " " * padding)
                frontier = FixtureFrontier(lambda _phase, _prompt: '{"action":"finish"}')
                frontier.provider, frontier.model = "anthropic", "claude-haiku-5-5"
                selected_scope = {**scope, "review_inputs": ["capacity.json"]}
                declared = json.dumps(selected_scope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                task = "Allocate capacity to the open records in the stated order."
                shared_task = f"{task}\n\nOperator-declared allocation scope for all arms:\n{declared}"
                harness = Harness(
                    Oracle(), frontier, FixtureWorkers(), max_calls=3, profile="enterprise", vorace=True,
                    cocoon=cocoon, records_plan=selected_scope, worker_policy="none",
                )
                report = harness.run(
                    self.root, shared_task, Verification(("check",)),
                )
                review = json.loads(frontier.calls[0][1])
                self.assertEqual(report.status, "verified")
                self.assertNotIn("private-record-marker", review["small_files"])
                if padding:
                    self.assertNotIn("capacity.json", review["input_files"])
                    self.assertNotIn(capacity, review["small_files"])
                    self.assertNotIn("records_review_inputs", report.frontier_phases[0])
                    self.assertNotIn("records_review_snapshot", report.frontier_phases[0])
                    self.assertNotIn("records_review_effort", report.frontier_phases[0])
                    self.assertEqual(review["task"], shared_task)
                    self.assertNotIn("operator_scope", review)
                elif cocoon == "full":
                    self.assertIn("capacity.json", review["input_files"])
                    self.assertNotIn(_ADDRESS, review["small_files"])
                    self.assertNotIn("records_review_snapshot", report.frontier_phases[0])
                    self.assertFalse(report.frontier_phases[0]["light_review_eligible"])
                else:
                    self.assertIn(capacity, review["small_files"])
                    self.assertIn("Apply operator_scope", frontier.systems[0])
                    self.assertEqual(review["task"], task)
                    self.assertEqual(review["operator_scope"], selected_scope)
                    self.assertEqual(report.frontier_phases[0]["records_review_inputs"], 1)
                    self.assertTrue(report.frontier_phases[0]["records_review_snapshot"])
                    self.assertEqual(report.frontier_phases[0]["records_review_effort"], "adaptive")
                    self.assertTrue(report.frontier_phases[0]["compact_supplied_records_review"])
                    self.assertFalse(frontier.options[0]["light_review"])

    def test_shared_payout_review_assembles_compact_versions_before_the_wide_packet(self):
        def write_csv(name, rows):
            with (self.root / name).open("w", newline="") as handle:
                writer = csv.DictWriter(handle, rows[0], lineterminator="\n")
                writer.writeheader()
                writer.writerows(rows)

        write_csv("register.csv", [item("001", note=_LOCAL_ROW), item("002", unit="GBP", note=_LOCAL_ROW)])
        write_csv("movements.csv", [change("001", entry="9"), change("001", entry="1000", available="2031-02-16", version="11")])
        (self.root / "contracts.json").write_text(json.dumps([term(note=_LOCAL_ROW)]))
        previous_csv = ",".join(PAYOUT_SCOPE["columns"])
        (self.root / "queue.csv").write_text(previous_csv + "\n")
        policy_text = "Verify the exact revision cutoff and reconcile the CSV and JSON.\n" + (
            "Retain the reported currencies and apply the stated integer half-up rounding.\n" * 43
        )
        (self.root / "policy.md").write_text(policy_text)
        scope = parse_records_plan_scope(json.dumps({
            "inputs": ["register.csv", "contracts.json", "movements.csv"], "policies": ["policy.md"],
            "csv": "queue.csv", "json": "summary.json", "payout": PAYOUT_SCOPE,
        }))
        task = "Prepare the proposal register using policy.md.\n\nOperator-declared payout calculation scope for all arms:\n" + (
            json.dumps(scope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        )

        class Oracle:
            def run(self, root, *_args, **_kwargs):
                with (root / "queue.csv").open(newline="") as handle:
                    rows = list(csv.DictReader(handle))
                summary = json.loads((root / "summary.json").read_text())
                matches = (len(rows) == 2 and rows[0]["revision"] == "10" and rows[0]["proposal"] == "4"
                           and rows[1]["proposal"] == "" and summary.get("waiting") == 1)
                return CommandResult(int(not matches), "The pair was checked")

        for strategy in ("vorace", "auto"):
            with self.subTest(strategy=strategy):
                (self.root / "queue.csv").write_text(previous_csv + "\n")
                (self.root / "summary.json").write_text("{}\n")
                frontier = FixtureFrontier(lambda _phase, _prompt: '{"action":"finish"}')
                frontier.input_bytes = 8000
                harness = Harness(Oracle(), frontier, FixtureWorkers(), max_calls=4, profile="enterprise",
                                  strategy=strategy, cocoon="false", records_plan=scope, worker_policy="none")
                with patch("mygalia.harness.fit_wide_review", side_effect=AssertionError("Duplicate full packet")):
                    report = harness.run(self.root, task, Verification(("check",)))
                self.assertEqual(report.status, "verified")
                self.assertTrue(report.settings["vorace"])
                self.assertEqual([phase for phase, _ in frontier.calls], ["review"])
                prompt = frontier.calls[0][1]
                review = json.loads(prompt)
                self.assertEqual(review["task"], task)
                self.assertEqual(review["previous_outputs"], {"queue.csv": previous_csv, "summary.json": "{}"})
                self.assertIn("policy.md\n" + policy_text, review["small_files"])
                for path in ("queue.csv", "summary.json"):
                    self.assertIn(f"{path}\n" + (self.root / path).read_text(), review["small_files"])
                self.assertNotIn(_LOCAL_ROW, prompt)
                self.assertEqual(review["patch"], "")
                self.assertTrue(frontier.options[0]["light_review"])
                self.assertTrue(report.frontier_phases[0]["records_review_snapshot"])
                self.assertLessEqual(len((frontier.systems[0] + prompt).encode()), frontier.input_bytes)

    def test_local_oracle_rejection_rolls_back_before_normal_frontier_fallback(self):
        private_source = "private_local_marker = 1\nresult = {}"
        initial = ((self.root / "queue.csv").read_bytes(), (self.root / "summary.json").read_bytes())

        class LocalWorkers(FixtureWorkers):
            def records_program_chat(self, _system, _prompt, *, usage, **_kwargs):
                usage.calls += 1
                return json.dumps({"program": private_source})

        def respond(phase, prompt):
            self.assertNotIn("private_local_marker", prompt)
            if phase == "records_plan":
                self.assertEqual(initial, ((self.root / "queue.csv").read_bytes(), (self.root / "summary.json").read_bytes()))
                self.assertNotIn("Prior attempt feedback", prompt)
                return "result = {}"
            return '{"action":"finish"}'

        local_result = {"rows": [["A", 3]], "summary": {"count": 1}}
        good_result = {"rows": [["A", 2]], "summary": {"count": 1}}
        frontier, workers = FixtureFrontier(respond), LocalWorkers()
        harness = Harness(FixtureOracle(), frontier, workers, max_calls=3, profile="enterprise",
                          vorace=True, records_plan=_SCOPE, records_local_first=True)
        with patch("mygalia.harness.run_records_program", side_effect=[
            CommandResult(0, json.dumps(local_result)), CommandResult(0, json.dumps(good_result)),
        ]):
            report = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.settings["records_plan_source"], "frontier")
        self.assertEqual([phase for phase, _ in frontier.calls], ["records_plan", "review"])
        self.assertEqual(report.workers[-1]["records_plan"]["rejection"], "oracle_rejected")

    def test_vorace_retries_the_local_plan_when_the_runtime_identifies_a_line(self):
        old = "decision = int('unavailable')"
        requests = []

        class LocalWorkers(FixtureWorkers):
            steps = 2

            def records_program_chat(self, _system, prompt, *, usage, **_kwargs):
                requests.append(prompt)
                usage.calls += 1
                if len(requests) == 1:
                    return old + "\nresult = {}"
                if "line 1 of the prior candidate" not in prompt or old not in prompt:
                    raise AssertionError("The second attempt needs the faulty statement")
                return json.dumps({"edits": [{"old": old, "new": "decision = 2"}]})

        frontier, workers = FixtureFrontier(lambda _phase, _prompt: '{"action":"finish"}'), LocalWorkers()
        harness = Harness(FixtureOracle(), frontier, workers, max_calls=1, profile="enterprise",
                          vorace=True, records_plan=_SCOPE, records_local_first=True)
        verdict = {"rows": [["A", 2]], "summary": {"count": 1}}
        with patch("mygalia.harness.run_records_program", side_effect=[
            CommandResult(2, "Records program failed (ValueError) at line 1\n"),
            CommandResult(0, json.dumps(verdict)),
        ]):
            report = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.settings["records_plan_source"], "local")
        self.assertEqual(len(frontier.calls), 1)
        self.assertEqual(report.workers[-2]["records_plan"]["runtime_line"], 1)
        self.assertTrue(report.workers[-1]["records_plan"]["exact_patch"])

    def test_vorace_can_repair_a_missing_local_result_without_a_line_number(self):
        requests = []
        prior = "rows = [['A', 2]]\nsummary = {'count': 1}"

        class LocalWorkers(FixtureWorkers):
            steps = 2

            def records_program_chat(self, _system, prompt, *, usage, **_kwargs):
                requests.append(prompt)
                usage.calls += 1
                if len(requests) == 1:
                    return prior
                return prior + "\nresult = {'rows': rows, 'summary': summary}"

        frontier, workers = FixtureFrontier(lambda _phase, _prompt: '{"action":"finish"}'), LocalWorkers()
        harness = Harness(FixtureOracle(), frontier, workers, max_calls=1, profile="enterprise",
                          vorace=True, records_plan=_SCOPE, records_local_first=True)
        verdict = {"rows": [["A", 2]], "summary": {"count": 1}}
        with patch("mygalia.harness.run_records_program", side_effect=[
            CommandResult(2, "Records result variable is missing\n"),
            CommandResult(0, json.dumps(verdict)),
        ]):
            report = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))
        self.assertIn("Assign result at the top level", requests[1])
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.settings["records_plan_source"], "local")
        self.assertEqual([phase for phase, _ in frontier.calls], ["final_review"])

    def test_csv_and_draft_have_one_review_with_full_policy_and_no_raw_inputs(self):
        private_message = "Subject: internal\n\nprivate-thread-marker\n"
        (self.root / "thread.eml").write_text(private_message, encoding="utf-8")
        (self.root / "client.eml").write_text("Subject: Draft\n\nPlaceholder\n", encoding="utf-8")
        rule = "Use the same queue priority in the CSV and draft."
        (self.root / "policy.md").write_text(rule, encoding="utf-8")
        scope = {
            "inputs": ["records.csv", "thread.eml"], "policies": ["policy.md"], "csv": "queue.csv",
            "prefix_columns": {"queue_priority": "P"},
            "draft": {"path": "client.eml", "headers": ["Subject"], "sections": ["Decision"]},
        }

        class Oracle:
            def run(self, root, *_args, **_kwargs):
                matches = ((root / "queue.csv").read_text() == _EXPECTED
                           and "A has priority P2." in (root / "client.eml").read_text())
                return CommandResult(int(not matches), "Pair checked")

        def respond(phase, prompt):
            self.assertNotIn(_LOCAL_ROW, prompt)
            self.assertNotIn("private-thread-marker", prompt)
            self.assertIn(rule, prompt)
            if phase == "records_plan":
                return "result = {}"
            packet = json.loads(prompt)
            self.assertEqual(packet["input_files"], ["policy.md"])
            self.assertIn("A has priority P2.", packet["small_files"])
            self.assertIn("A,P2", packet["small_files"])
            return '{"action":"finish"}'

        def compute(_sandbox, _source, inputs):
            self.assertEqual(inputs["thread.eml"], [{"text": private_message}])
            return CommandResult(0, json.dumps({
                "rows": [["A", 2]], "summary": {"headers": ["Status"], "sections": ["A has priority P2."]},
            }))

        frontier, workers = FixtureFrontier(respond), FixtureWorkers()
        harness = Harness(Oracle(), frontier, workers, max_calls=4, profile="enterprise",
                          vorace=True, cocoon="false", records_plan=scope)
        with patch("mygalia.harness.run_records_program", side_effect=compute):
            report = harness.run(self.root, "Build the intake queue and draft a reply.", Verification(("check",)))
        self.assertEqual(report.status, "verified")
        self.assertEqual([phase for phase, _ in frontier.calls], ["records_plan", "review"])
        self.assertEqual(frontier.systems[-1], RECORDS_DRAFT_REVIEW_SYSTEM + RECORDS_EXECUTED_PROGRAM_GUIDANCE)
        self.assertEqual(json.loads(frontier.calls[-1][1])["executed_program"], "result = {}")
        self.assertTrue(report.frontier_phases[-1]["complete_records_review"])
        self.assertEqual(workers.calls, ["spider"])

    def test_declared_settlement_has_one_review_and_keeps_the_pair_transactional(self):
        ledger, draft = self.root / "queue.csv", self.root / "client.eml"
        header = b"reference,revision,decision,autorise_centimes,motif\n"
        original_csv = header + b"CL-000,1,ATTENTE,0,previous\n"
        original_draft = b"To: previous@example.test\nSubject: Previous state\n\nPrevious draft.\n"
        expected_csv = header + (b"CL-101,1,PARTIEL,6000,plafond_justificatifs\n"
                                 b"CL-102,1,PARTIEL,3000,plafond_enveloppe\n")
        address = "authorized@example.test"
        (self.root / "claims.csv").write_text(
            "compte,devise,reference,revision,recu_utc,etat,priorite,demande_cents\n"
            "atelier,EUR,CL-101,1,2026-03-31T12:00:00Z,INSTRUIT,P1,8000\n"
            "atelier,EUR,CL-102,1,2026-03-31T11:00:00Z,INSTRUIT,P2,5000\n",
        )
        (self.root / "pieces.csv").write_text(
            "compte,devise,reference,piece,validee_utc,etat,justifie_cents\n"
            "atelier,EUR,CL-101,private-piece-a,2026-03-31T11:00:00Z,VALIDEE,6000\n"
            "atelier,EUR,CL-102,private-piece-b,2026-03-31T11:00:00Z,VALIDEE,5000\n",
        )
        policy_text = "Allocate in priority order, then draft to the current authorized recipient.\n"
        (self.root / "policy.md").write_text(policy_text)
        contacts = self.root / "contacts.csv"
        authorized_contact = ("compte,remise,revision,recu_utc,etat,nom,adresse\n"
                              f"atelier,LOT-42,2,2026-03-31T11:00:00Z,AUTORISE,Alex Example,{address}\n")
        competing_contact = "atelier,LOT-42,2,2026-03-31T11:00:00Z,AUTORISE,Jordan Example,alt@example.test\n"
        scope = {
            "inputs": ["claims.csv", "pieces.csv", "contacts.csv"], "policies": ["policy.md"], "csv": "queue.csv",
            "draft": {"path": "client.eml", "headers": ["To", "Subject"], "max_words": 100,
                      "sections": ["salutation", "propositions", "total", "validation"]},
            "settlement": {
                "partition": {"tenant": "atelier", "currency": "EUR", "batch": "LOT-42"},
                "cutoff": "2026-03-31T12:00:00Z", "budget": 9000, "priorities": ["P1", "P2"],
                "claims": {"table": "claims.csv", "eligible": "INSTRUIT", "withdrawn": "RETIRE", "columns": {
                    "tenant": "compte", "currency": "devise", "id": "reference", "rev": "revision",
                    "known": "recu_utc", "state": "etat", "priority": "priorite", "amount": "demande_cents",
                }},
                "proofs": {"table": "pieces.csv", "validated": "VALIDEE", "columns": {
                    "tenant": "compte", "currency": "devise", "id": "reference", "piece": "piece",
                    "known": "validee_utc", "state": "etat", "amount": "justifie_cents",
                }},
                "recipient": {"table": "contacts.csv", "authorized": "AUTORISE", "columns": {
                    "tenant": "compte", "batch": "remise", "rev": "revision", "known": "recu_utc",
                    "state": "etat", "name": "nom", "address": "adresse",
                }},
                "columns": {"reference": "id", "revision": "revision", "decision": "status",
                            "autorise_centimes": "amount", "motif": "reason"},
                "outcomes": {
                    "conflict": ["REVOIR", "revision_concurrente"], "withdrawn": ["ANNULE", "dossier_retire"],
                    "missing": ["ATTENTE", "piece_manquante"], "full": ["PROPOSE", "integral"],
                    "proof_cap": ["PARTIEL", "plafond_justificatifs"], "envelope_cap": ["PARTIEL", "plafond_enveloppe"],
                    "exhausted": ["ATTENTE", "enveloppe_epuisee"],
                },
                "message": {
                    "subject": "Proposition — {batch}", "line": "{id} : {amount}", "empty": "Aucune proposition.",
                    "sections": {"salutation": "Bonjour {recipient_name},", "propositions": "{proposals}",
                                 "total": "Total proposé : {total}", "validation": "En attente de validation interne."},
                },
            },
        }
        expected_mail_lines = ("CL-101 : 60,00 EUR", "CL-102 : 30,00 EUR", "Total proposé : 90,00 EUR")

        def verify_pair(csv_data, email_data):
            self.assertEqual(csv_data, expected_csv)
            message = BytesParser(policy=email_policy.default).parsebytes(email_data)
            self.assertEqual([contact.addr_spec for contact in message["To"].addresses], [address])
            self.assertEqual(str(message["Subject"]), "Proposition — LOT-42")
            self.assertNotIn("Cc", message)
            self.assertNotIn("Bcc", message)
            body = message.get_content().splitlines()
            self.assertIn("Bonjour Alex Example,", body)
            self.assertEqual([line for line in body if line.startswith(("CL-", "Total proposé"))], list(expected_mail_lines))

        for scenario, cocoon in (("success", "false"), ("success", "partial"), ("success", "full"),
                                 ("ambiguous_recipient", "false"), ("rejected_pair", "false"),
                                 ("reviewer_stop", "full"), ("reviewer_repair", "partial"),
                                 ("reviewer_change", "false"), ("audited", "full"),
                                 ("audited_mutation", "false"), ("audited_external_rejected", "false")):
            with self.subTest(scenario=scenario, cocoon=cocoon):
                reaches_review = scenario == "success" or scenario.startswith("reviewer_")
                audited = scenario.startswith("audited")
                ledger.write_bytes(original_csv)
                draft.write_bytes(original_draft)
                ledger.chmod(0o640)
                draft.chmod(0o600)
                contacts.write_text(authorized_contact + (competing_contact if scenario == "ambiguous_recipient" else ""))
                before = Workspace(self.root).snapshot()
                observed = []

                class Oracle:
                    def run(self, _root, *_args, **_kwargs):
                        csv_data, email_data = ledger.read_bytes(), draft.read_bytes()
                        if (csv_data, email_data) == (original_csv, original_draft):
                            observed.append("starter")
                            return CommandResult(1, "The old outputs still require settlement.")
                        verify_pair(csv_data, email_data)
                        observed.append("new_pair")
                        rejected = scenario in {"rejected_pair", "audited_external_rejected"}
                        return CommandResult(int(rejected), "The independent check ran on both outputs.")

                def respond(phase, prompt):
                    self.assertTrue(reaches_review)
                    self.assertEqual(phase, "review")
                    self.assertIn("new_pair", observed)
                    verify_pair(ledger.read_bytes(), draft.read_bytes())
                    packet = json.loads(prompt)
                    self.assertEqual(packet["operator_scope"], scope)
                    receipt = packet["calculation_receipt"]
                    self.assertEqual(receipt["fields"],
                                     ["id", "rev", "distinct_winners", "state", "priority", "demand_cents", "proof_cents",
                                      "balance_before_cents"])
                    self.assertEqual(receipt["claims"], [["CL-101", 1, 1, "INSTRUIT", "P1", 8000, 6000, 9000],
                                                        ["CL-102", 1, 1, "INSTRUIT", "P2", 5000, 5000, 3000]])
                    self.assertEqual(receipt["mandate"]["rev"], 2)
                    self.assertEqual(receipt["mandate"]["distinct_winners"], 1)
                    supplied = packet["small_files"]
                    self.assertIn("policy.md\n" + policy_text, supplied)
                    self.assertIn(f"{ledger.name}\n" + ledger.read_text(), supplied)
                    self.assertNotIn("private-piece-a", prompt)
                    expected_draft = draft.read_text()
                    if cocoon != "false":
                        wire_lines = supplied.splitlines()
                        alias_address, = [line.removeprefix("To: ") for line in wire_lines if line.startswith("To: ")]
                        alias_name, = [line.removeprefix("Bonjour ").removesuffix(",") for line in wire_lines
                                       if line.startswith("Bonjour ")]
                        for alias in (alias_address, alias_name):
                            self.assertRegex(alias, r"^__COCOON_[0-9a-f]+_[0-9]+__$")
                        self.assertNotIn(address, prompt)
                        self.assertNotIn("previous@example.test", prompt)
                        self.assertNotIn("Alex Example", prompt)
                        expected_draft = expected_draft.replace(address, alias_address).replace("Alex Example", alias_name)
                        self.assertEqual(receipt["mandate"]["address"], alias_address)
                        self.assertEqual(receipt["mandate"]["name"], alias_name)
                    else:
                        self.assertEqual(receipt["mandate"]["address"], address)
                        self.assertEqual(receipt["mandate"]["name"], "Alex Example")
                    self.assertIn(f"{draft.name}\n" + expected_draft, supplied)
                    if scenario == "reviewer_stop":
                        return '{"action":"stop","reason":"missing_evidence"}'
                    if scenario == "reviewer_repair":
                        return json.dumps({"action": "repair", "summary": "The reviewer requests different wording.",
                                           "path": draft.name, "quote": "Total proposé : 90,00 EUR"})
                    if scenario == "reviewer_change":
                        return json.dumps({"action": "change", "items": [
                            {"path": draft.name, "old": "Total proposé : 90,00 EUR", "new": "Total proposé : 91,00 EUR"},
                        ]})
                    return '{"action":"finish"}'

                frontier, workers = FixtureFrontier(respond), FixtureWorkers()
                worker_policy = "none" if scenario == "success" else "local"

                def calculate(*args):
                    result, receipt = settlement_result(*args)
                    if scenario == "audited_mutation":
                        result["rows"][0]["autorise_centimes"] += 100
                        result["rows"][1]["autorise_centimes"] -= 100
                        sections = result["summary"]["sections"]
                        sections["propositions"] = sections["propositions"].replace("60,00", "61,00").replace("30,00", "29,00")
                    return result, receipt

                run_scope = {**scope, "settlement_review": "audit"} if audited else scope
                harness = Harness(Oracle(), frontier, workers, max_calls=0 if audited else 5, profile="enterprise",
                                  strategy="auto", cocoon=cocoon, records_plan=run_scope, worker_policy=worker_policy)
                with (patch("mygalia.harness.run_records_program",
                            side_effect=AssertionError("Declared settlement needs no generated program")),
                      patch("mygalia.harness.settlement_result", side_effect=calculate),
                      patch.object(records_plan, "_replace", wraps=records_plan._replace) as replace):
                    report = harness.run(self.root, "Prepare the settlement ledger and unsent draft.", Verification(("check",)))

                after = Workspace(self.root).snapshot()
                self.assertEqual({name: digest for name, digest in after.items() if name not in {ledger.name, draft.name}},
                                 {name: digest for name, digest in before.items() if name not in {ledger.name, draft.name}})
                self.assertEqual((ledger.stat().st_mode & 0o777, draft.stat().st_mode & 0o777), (0o640, 0o600))
                self.assertTrue(all(worker == "spider" for worker in workers.calls))
                self.assertEqual(observed[0], "starter")
                if reaches_review:
                    self.assertEqual(report.status, "verified" if scenario == "success" else "stopped")
                    self.assertEqual(report.settings["records_plan_source"], "settlement")
                    self.assertEqual([phase for phase, _ in frontier.calls], ["review"])
                    self.assertEqual([turn["phase"] for turn in report.frontier_phases], ["review"])
                    self.assertTrue(report.frontier_phases[0]["settlement_review"])
                    schema = frontier.options[0]["format_schema"]
                    self.assertEqual(set(schema["properties"]), {"action", "reason"})
                    self.assertEqual(schema["properties"]["action"]["enum"], ["finish", "stop"])
                    if scenario == "reviewer_stop":
                        self.assertEqual(report.frontier_phases[0]["review_rejected_reason"], "missing_evidence")
                    self.assertEqual(report.verification["code"], 0)
                    self.assertEqual(replace.call_count, 2)
                    verify_pair(ledger.read_bytes(), draft.read_bytes())
                elif scenario == "audited":
                    self.assertEqual(report.status, "verified")
                    self.assertEqual(report.settings["settlement_review"], "audit")
                    self.assertEqual(frontier.calls, [])
                    self.assertEqual(report.workers[0]["records_plan"]["settlement_audit"], "verified")
                    self.assertEqual(replace.call_count, 2)
                    verify_pair(ledger.read_bytes(), draft.read_bytes())
                else:
                    self.assertNotEqual(report.status, "verified")
                    self.assertEqual(frontier.calls, [])
                    self.assertEqual(after, before)
                    self.assertEqual((ledger.read_bytes(), draft.read_bytes()), (original_csv, original_draft))
                    if scenario == "ambiguous_recipient":
                        replace.assert_not_called()
                        self.assertNotIn("new_pair", observed)
                    elif scenario == "audited_mutation":
                        self.assertEqual(report.workers[0]["records_plan"]["rejection"], "settlement_audit")
                        self.assertNotIn("new_pair", observed)
                        self.assertEqual(replace.call_count, 4)
                    else:
                        self.assertIn("new_pair", observed)
                        self.assertEqual(replace.call_count, 4)

    def test_records_draft_retry_only_exposes_a_declared_public_assertion(self):
        label = "diffusion_destinataire"
        private_detail = "Private guard detail: do not relay the recipient comparison."
        draft = self.root / "client.eml"
        original_draft = "Subject: Draft\n\nPlaceholder\n"
        original_csv = "case_id,queue_priority\n"
        scope = {
            "inputs": ["records.csv"], "policies": ["policy.md"], "csv": "queue.csv",
            "prefix_columns": {"queue_priority": "P"},
            "draft": {"path": "client.eml", "headers": ["To", "Subject"], "sections": ["Decision"]},
        }
        task = "Build the intake queue and an unsent draft for the recipient in the assigned row."
        (self.root / "policy.md").write_text("Use the same queue priority in the CSV and draft.\n")
        for declared, failure, expected in (
            ((label,), label, label),
            ((label,), label + "_inconnue", None),
            ((), label, None),
        ):
            with self.subTest(declared=declared, failure=failure):
                draft.write_text(original_draft)
                (self.root / "queue.csv").write_text(original_csv)
                checks, proposals = [], []

                class Checks:
                    def run(self, root, argv, **_kwargs):
                        if argv == ["primary"]:
                            return CommandResult(int((root / "queue.csv").read_text() != _EXPECTED), "CSV checked")
                        assert argv == ["public-guard"]
                        matches = (root / "client.eml").read_text().startswith(f"To: {_ADDRESS}\n")
                        checks.append(matches)
                        return CommandResult(0, "Draft checked") if matches else CommandResult(
                            1, f"{private_detail}\nAssertionError: {failure}\n",
                        )

                def respond(phase, _prompt):
                    if phase != "records_plan":
                        return '{"action":"finish"}'
                    self.assertEqual(draft.read_text(), original_draft)
                    self.assertEqual((self.root / "queue.csv").read_text(), original_csv)
                    address = "unapproved@example.test" if not proposals else _ADDRESS
                    output = {"rows": [["A", 2]], "summary": {
                        "headers": [address, "Queue status"], "sections": ["A has priority P2."],
                    }}
                    program = f"result = {output!r}"
                    proposals.append(program)
                    return json.dumps({"program": program})

                def compute(_sandbox, source, inputs):
                    program, helpers = records_runtime._prepare_program(source)
                    namespace = {**helpers, "inputs": inputs, "__builtins__": records_runtime._BUILTINS}
                    exec(program, namespace)
                    return CommandResult(0, json.dumps(namespace["result"]))

                frontier = FixtureFrontier(respond)
                frontier.provider, frontier.model = "anthropic", "claude-haiku-5-5"
                harness = Harness(Checks(), frontier, FixtureWorkers(), max_calls=3, profile="enterprise",
                                  vorace=True, cocoon="false", records_plan=scope, worker_policy="none")
                verification = Verification(("primary",), supplemental=Verification(("public-guard",)),
                                            public_assertions=declared)
                with patch("mygalia.harness.run_records_program", side_effect=compute):
                    report = harness.run(self.root, task, verification)

                self.assertEqual([phase for phase, _ in frontier.calls], ["records_plan", "records_plan", "final_review"])
                first, retry, review = report.frontier_phases
                self.assertEqual((first["rejection"], first["runtime_exit"], first["oracle_exit"]),
                                 ("oracle_rejected", 0, 1))
                self.assertEqual(first.get("public_diagnostic"), expected)
                self.assertEqual(retry["oracle_exit"], 0)
                self.assertEqual(review["action"], "finish")
                self.assertEqual(report.status, "verified")
                self.assertEqual(checks, [False, True, True])
                self.assertNotIn(private_detail, json.dumps(report.frontier_phases))
                for index, (_, prompt) in enumerate(frontier.calls):
                    self.assertNotIn(private_detail, prompt)
                    self.assertEqual(label in prompt, expected is not None and index == 1)
                if expected is None:
                    self.assertIn("Review the complete policy", frontier.calls[1][1])

    def test_rejected_plan_keeps_a_review_call_and_falls_back_to_native_worker(self):
        def respond(phase, _prompt):
            return "result = {}" if phase == "records_plan" else '{"action":"finish"}'

        frontier, workers = FixtureFrontier(respond), FixtureWorkers()
        harness = Harness(FixtureOracle(), frontier, workers, max_calls=3, profile="enterprise",
                          vorace=True, cocoon="false", records_plan=_SCOPE)
        with patch("mygalia.harness.run_records_program", return_value=CommandResult(2, "rejected")) as runtime:
            result = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))

        self.assertEqual(result.status, "verified")
        self.assertIn("records_plan_rejected", result.events)
        self.assertEqual(workers.calls, ["spider", "tarantula"])
        self.assertEqual([phase for phase, _ in frontier.calls], ["records_plan", "records_plan", "final_review"])
        self.assertEqual(runtime.call_count, 2)
        self.assertEqual(result.frontier["calls"], 3)
        self.assertEqual([turn.get("rejected_stage") for turn in result.frontier_phases], ["runtime", "runtime", None])
        self.assertIn("Execution rejected the source", frontier.calls[1][1])

    def run_review_repair(self, write, verdict, *, oracle=None):
        outputs = {"rows": [{"case_id": "A", "queue_priority": 2}], "summary": {"count": 1}}
        decisions = iter(("result = {}", _REVIEW_REPAIR, verdict))

        def respond(phase, _prompt):
            decision = next(decisions)
            return decision(phase) if callable(decision) else decision

        frontier, workers = FixtureFrontier(respond), FixtureWorkers()
        run_worker = workers.run

        def worker(kind, root, instruction, **kwargs):
            if kind != "tarantula":
                return run_worker(kind, root, instruction, **kwargs)
            workers.calls.append(kind)
            self.assertIn("Edit only the two declared CSV and JSON output files.", instruction)
            write(root)
            return WorkerReport(kind, 0, {}, Usage())

        harness = Harness(oracle or FixtureOracle(), frontier, workers, max_calls=5, profile="enterprise",
                          vorace=True, cocoon="false", records_plan=_SCOPE)
        with (patch.object(workers, "run", side_effect=worker),
              patch("mygalia.harness.run_records_program", return_value=CommandResult(0, json.dumps(outputs)))):
            report = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))
        self.assertEqual(workers.calls, ["spider", "tarantula"])
        self.assertEqual((self.root / "records.csv").read_bytes(), self.before)
        self.assertEqual(report.frontier_phases[0]["oracle_exit"], 0)
        self.assertTrue(all(turn["phase"] != "work" for turn in report.frontier_phases))
        return report, frontier

    @staticmethod
    def corrupt_both_outputs(root):
        (root / "queue.csv").write_text(_EXPECTED.replace("P2", "P9"))
        (root / "queue.csv").chmod(0o644)
        (root / "summary.json").write_text('{"count":9}\n')

    def test_failed_review_repair_restores_both_outputs_and_requires_a_verdict(self):
        (self.root / "queue.csv").chmod(0o600)
        report, frontier = self.run_review_repair(self.corrupt_both_outputs, _REVIEW_REPAIR)

        self.assertEqual((report.status, report.verification["code"]), ("stopped", 0))
        self.assertEqual(report.frontier_phases[1]["records_repair"], "restored")
        self.assertEqual([phase for phase, _ in frontier.calls], ["records_plan", "review", "reconsider"])
        self.assertIn("restored and passed", frontier.systems[-1])
        self.assertEqual((self.root / "queue.csv").read_text(), _EXPECTED)
        self.assertEqual((self.root / "queue.csv").stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads((self.root / "summary.json").read_text()), {"count": 1})

    def test_restored_pair_can_close_only_after_a_supported_retraction(self):
        action = json.dumps({"action": "retract", "summary": "The existing queue satisfies the policy.",
                             "path": "queue.csv", "quote": _EXPECTED.strip()})
        report, _ = self.run_review_repair(self.corrupt_both_outputs, action)

        self.assertEqual((report.status, report.verification["code"]), ("verified", 0))
        self.assertEqual(report.frontier_phases[1]["records_repair"], "restored")
        self.assertEqual(report.frontier_phases[-1]["action"], "retract")

    def test_good_review_repair_keeps_the_new_outputs_for_normal_review(self):
        class PermissiveLabelOracle(FixtureOracle):
            def run(self, root, *_args, **_kwargs):
                summary = json.loads((root / "summary.json").read_text())
                complete = (root / "queue.csv").read_text() == _EXPECTED and summary.get("count") == 1
                return CommandResult(int(not complete), "Output pair independently checked")

        def fix(root):
            (root / "summary.json").write_text('{"count":1,"label":"processed"}\n')

        report, frontier = self.run_review_repair(fix, '{"action":"finish"}', oracle=PermissiveLabelOracle())

        self.assertEqual((report.status, report.verification["code"]), ("verified", 0))
        self.assertEqual(report.frontier_phases[1]["records_repair"], "passed")
        self.assertEqual([phase for phase, _ in frontier.calls], ["records_plan", "review", "review"])
        self.assertEqual(json.loads((self.root / "summary.json").read_text()), {"count": 1, "label": "processed"})

    def test_failed_out_of_scope_repair_stops_without_overwriting_other_edits(self):
        def write(root):
            self.corrupt_both_outputs(root)
            (root / "policy.md").write_text("Edited outside the declared output pair.\n")

        report, frontier = self.run_review_repair(write, None)

        self.assertEqual((report.status, report.verification["code"]), ("stopped", 1))
        self.assertEqual(report.frontier_phases[1]["records_repair"], "out_of_scope")
        self.assertEqual([phase for phase, _ in frontier.calls], ["records_plan", "review"])
        self.assertEqual((self.root / "policy.md").read_text(), "Edited outside the declared output pair.\n")
        self.assertIn("P9", (self.root / "queue.csv").read_text())

    def test_repair_rollback_refuses_a_competing_edit_during_verification(self):
        class CompetingEditOracle(FixtureOracle):
            wrote = False

            def run(self, root, *_args, **_kwargs):
                result = super().run(root)
                if result.code and "P9" in (root / "queue.csv").read_text() and not self.wrote:
                    self.wrote = True
                    (root / "summary.json").write_text('{"count":99}\n')
                return result

        report, frontier = self.run_review_repair(self.corrupt_both_outputs, None, oracle=CompetingEditOracle())

        self.assertEqual((report.status, report.verification["code"]), ("stopped", 1))
        self.assertEqual(report.frontier_phases[1]["records_repair"], "restore_failed")
        self.assertEqual([phase for phase, _ in frontier.calls], ["records_plan", "review"])
        self.assertIn("P9", (self.root / "queue.csv").read_text())
        self.assertEqual(json.loads((self.root / "summary.json").read_text()), {"count": 99})

    def test_change_during_reconsideration_invalidates_the_restored_revision(self):
        def edit_and_retract(phase):
            self.assertEqual(phase, "reconsider")
            (self.root / "summary.json").write_text('{"count":99}\n')
            return json.dumps({"action": "retract", "summary": "The original queue was valid.",
                               "path": "queue.csv", "quote": _EXPECTED.strip()})

        report, _ = self.run_review_repair(self.corrupt_both_outputs, edit_and_retract)

        self.assertEqual((report.status, report.verification["code"]), ("stopped", 1))
        self.assertIn("stale_verification", report.events)
        self.assertEqual(json.loads((self.root / "summary.json").read_text()), {"count": 99})

    def test_repairs_a_non_scalar_output_with_an_exact_patch_to_masked_prior_code(self):
        self.replay_records_repair()

    def test_repairs_oracle_rejection_from_exact_masked_excerpts_under_budget(self):
        self.replay_records_repair(use_excerpt=True)

    def test_structured_retry_with_excerpts_may_return_a_complete_program(self):
        self.replay_records_repair(use_excerpt=True, full_replacement=True)

    def replay_records_repair(self, *, use_excerpt=False, full_replacement=False):
        bad_amount = "1" if use_excerpt else "[2]"
        invalid = f"rows = [[row['case_id'], {bad_amount}] for row in selected]"
        corrected = "rows = [[row['case_id'], 2] for row in selected]"
        original = None
        initial_prompt = None
        calls = []
        filler = ("".join(f"note_{index:02} = {('unrelated-static-text-' * 10)!r}\n" for index in range(44))
                  if use_excerpt else "")
        private_oracle_note = "private result detail from an oracle rejection"
        input_limit = 12000 if use_excerpt else 8000
        if use_excerpt:
            with (self.root / "policy.md").open("a") as stream:
                stream.write("Rule commentary remains part of the complete policy. " * 54)

        def respond(phase, prompt):
            nonlocal original, initial_prompt
            self.assertNotIn(_LOCAL_ROW, prompt)
            self.assertNotIn(_ADDRESS, prompt)
            self.assertNotIn(private_oracle_note, prompt)
            calls.append(phase)
            if phase != "records_plan":
                self.assertIn("verified together", prompt)
                return '{"action":"finish"}'
            if original is None:
                initial_prompt = prompt
                alias = next(word for word in prompt.split() if word.startswith("__COCOON_"))
                original = (f"target = {alias!r}\n"
                            "selected = [row for row in inputs['records.csv'] if row['team'] == target]\n"
                            + invalid + "\nresult = {'rows': rows, 'summary': {'count': len(rows)}}")
                original = filler + original
                return json.dumps({"program": original}) if use_excerpt else original
            self.assertTrue(prompt.startswith(initial_prompt + "\n\nPrior attempt feedback:\n"))
            if use_excerpt:
                evidence = prompt.split("Partial prior candidate (untrusted code):\n", 1)[1]
                self.assertGreater(len((initial_prompt + original).encode()), input_limit)
                shown = "".join(block["code"] for block in json.loads(evidence)["blocks"])
                self.assertIn(invalid, shown)
                self.assertIn("__COCOON_", shown)
                self.assertIn("Review the complete policy", prompt)
                self.assertNotIn("note_00", shown)
                self.assertIn("note_43", shown)
            else:
                evidence = prompt.split("Prior candidate (untrusted code):\n", 1)[1]
                self.assertEqual(json.loads(evidence), {"program": original})
                self.assertIn("Invalid CSV column 2 (1-based)", prompt)
            self.assertEqual((self.root / "queue.csv").read_text(), "case_id,queue_priority\n")
            self.assertEqual(json.loads((self.root / "summary.json").read_text()), {})
            if full_replacement:
                return json.dumps({"program": original.removeprefix(filler).replace(invalid, corrected)})
            edit = {"edits": [{"old": invalid, "new": corrected}]}
            return json.dumps({"program": json.dumps(edit)})

        def compute(_sandbox, source, inputs):
            self.assertIn(repr(_ADDRESS), source)
            self.assertEqual(inputs["records.csv"][0]["reference"], _LOCAL_ROW)
            program, helpers = records_runtime._prepare_program(source)
            namespace = {**helpers, "inputs": inputs, "__builtins__": records_runtime._BUILTINS}
            exec(program, namespace)
            return CommandResult(0, json.dumps(namespace["result"]))

        class OracleWithPrivateDiagnostic(FixtureOracle):
            def run(self, *args, **kwargs):
                outcome = super().run(*args, **kwargs)
                return CommandResult(1, private_oracle_note) if outcome.code else outcome

        frontier, workers = FixtureFrontier(respond), FixtureWorkers()
        frontier.input_bytes = input_limit
        if use_excerpt:
            frontier.provider, frontier.model = "anthropic", "claude-haiku-5-5"
        harness = Harness(OracleWithPrivateDiagnostic(), frontier, workers, max_calls=3, profile="enterprise",
                          vorace=True, cocoon="full", records_plan=_SCOPE)
        with patch("mygalia.harness.run_records_program", side_effect=compute) as runtime:
            report = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))

        self.assertEqual((report.status, report.settings["records_plan"]), ("verified", "verified"))
        first, retry, review = report.frontier_phases
        self.assertIs(first.get("structured_program", False), use_excerpt)
        self.assertIs(retry.get("structured_program", False), use_excerpt)
        self.assertEqual(first["rejection"], "oracle_rejected" if use_excerpt else "output_cell_type")
        self.assertIs(first["oracle_called"], use_excerpt)
        self.assertTrue(retry["prior_candidate_shown"])
        self.assertEqual(retry["prior_candidate_mode"], "excerpt" if use_excerpt else "full")
        self.assertEqual(retry.get("exact_patch", False), not full_replacement)
        self.assertEqual(retry["oracle_exit"], 0)
        retry_bytes = len((frontier.systems[1] + frontier.calls[1][1]).encode())
        self.assertLessEqual(retry_bytes, input_limit)
        if use_excerpt:
            self.assertGreater(retry_bytes, input_limit - 250)
            self.assertIn('string key "program"', frontier.systems[0])
        for options in frontier.options[:2]:
            self.assertEqual(options.get("format_schema"), records_runtime.WORKBOOK_PROGRAM_FORMAT if use_excerpt else None)
        self.assertEqual(review["request_phase"], "final_review")
        self.assertEqual(calls, ["records_plan", "records_plan", "final_review"])
        self.assertEqual(workers.calls, ["spider"])
        self.assertEqual(runtime.call_count, 2)
        self.assertEqual((self.root / "records.csv").read_bytes(), self.before)

    def test_auto_routes_a_bounded_plan_with_long_policy_without_a_paid_classification(self):
        (self.root / "policy.md").write_text("Complete policy evidence. " * 148)
        frontier, workers = FixtureFrontier(
            lambda phase, _prompt: "result = {}" if phase == "records_plan" else '{"action":"finish"}',
        ), FixtureWorkers()
        harness = Harness(FixtureOracle(), frontier, workers, max_calls=2, profile="enterprise",
                          strategy="auto", cocoon="false", records_plan=_SCOPE)
        with patch("mygalia.harness.run_records_program", return_value=CommandResult(2, "rejected")):
            result = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))

        self.assertEqual(result.status, "verified")
        self.assertEqual((result.settings["route"]["source"], result.settings["route"]["mode"]), ("local", "vorace"))
        self.assertEqual([phase for phase, _ in frontier.calls], ["records_plan", "final_review"])

    def test_first_complete_records_review_can_use_light_effort_with_cocoon_auto(self):
        complete = 'Use the declared rule and verify the completed queue and count.\n'
        verdict = {"rows": [{"case_id": "A", "queue_priority": 2}], "summary": {"count": 1}}
        for policy, expected in ((complete, True), (complete + f"Team: {_ADDRESS}\n", False)):
            with self.subTest(light_review=expected):
                (self.root / "policy.md").write_text(policy)
                (self.root / "queue.csv").write_text("case_id,queue_priority\n")
                (self.root / "summary.json").write_text("{}\n")
                frontier = FixtureFrontier(
                    lambda phase, _prompt: "result = {}" if phase == "records_plan" else '{"action":"finish"}',
                )
                harness = Harness(FixtureOracle(), frontier, FixtureWorkers(), max_calls=4, profile="enterprise",
                                  vorace=True, cocoon="auto", records_plan=_SCOPE)
                with patch("mygalia.harness.run_records_program", return_value=CommandResult(0, json.dumps(verdict))):
                    result = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))
                self.assertEqual(result.status, "verified")
                self.assertEqual([phase for phase, _ in frontier.calls], ["records_plan", "review"])
                self.assertIs(result.frontier_phases[-1]["light_review_eligible"], expected)
                self.assertIs(frontier.systems[-1].startswith(RECORDS_PLAN_REVIEW_SYSTEM), expected)
                self.assertIs(result.frontier_phases[-1].get("complete_records_review", False), expected)
                packet = json.loads(frontier.calls[-1][1])
                self.assertEqual(packet["uncovered_files"], 0)
                self.assertIs("executed_program" in packet, expected)
                self.assertIn("policy.md\n" + complete, packet["small_files"])
                self.assertIn("queue.csv\n" + _EXPECTED, packet["small_files"])
                self.assertIn("+++ summary.json", packet["patch"])
                self.assertNotIn(_LOCAL_ROW, frontier.calls[-1][1])
                self.assertNotIn(_ADDRESS, frontier.calls[-1][1])

    def test_missing_policy_or_incomplete_patch_keeps_regular_records_review(self):
        (self.root / "policy.md").write_text("Compare the queue and declared count.\n")
        verdict = {"rows": [{"case_id": "A", "queue_priority": 2}], "summary": {"count": 1}}
        for lost in ("policy", "patch"):
            with self.subTest(lost=lost):
                (self.root / "queue.csv").write_text("case_id,queue_priority\n")
                (self.root / "summary.json").write_text("{}\n")

                def bounded(*args, **kwargs):
                    prompt, files = fit_wide_review(*args, **kwargs)
                    packet = json.loads(prompt)
                    if lost == "policy":
                        files = tuple(item for item in files if not item.startswith("policy.md\n"))
                        packet["small_files"] = "\n\n".join(files)
                    else:
                        packet["patch"] = packet["patch"].partition("--- summary.json")[0].rstrip()
                    return json.dumps(packet, ensure_ascii=False, separators=(",", ":")), files

                frontier = FixtureFrontier(
                    lambda phase, _prompt: "result = {}" if phase == "records_plan" else '{"action":"finish"}',
                )
                harness = Harness(FixtureOracle(), frontier, FixtureWorkers(), max_calls=4, profile="enterprise",
                                  vorace=True, cocoon="false", records_plan=_SCOPE)
                with (patch("mygalia.harness.run_records_program", return_value=CommandResult(0, json.dumps(verdict))),
                      patch("mygalia.harness.fit_wide_review", side_effect=bounded)):
                    result = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))
                self.assertEqual(result.status, "verified")
                self.assertFalse(result.frontier_phases[-1]["light_review_eligible"])
                self.assertNotEqual(frontier.systems[-1], RECORDS_PLAN_REVIEW_SYSTEM)

    def test_records_review_guide_does_not_change_the_evidence_or_require_extra_budget(self):
        (self.root / "policy.md").write_text("Compare the queue and declared count.\n")
        verdict = {"rows": [{"case_id": "A", "queue_priority": 2}], "summary": {"count": 1}}
        captures = []
        for guide in (RECORDS_PLAN_REVIEW_SYSTEM, "Oversized system " * 1000):
            (self.root / "queue.csv").write_text("case_id,queue_priority\n")
            (self.root / "summary.json").write_text("{}\n")
            frontier = FixtureFrontier(
                lambda phase, _prompt: "result = {}" if phase == "records_plan" else '{"action":"finish"}',
            )
            harness = Harness(FixtureOracle(), frontier, FixtureWorkers(), max_calls=4, profile="enterprise",
                              vorace=True, cocoon="false", records_plan=_SCOPE)
            with (patch("mygalia.harness.RECORDS_PLAN_REVIEW_SYSTEM", guide),
                  patch("mygalia.harness.run_records_program", return_value=CommandResult(0, json.dumps(verdict)))):
                result = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))
            self.assertEqual(result.status, "verified")
            self.assertTrue(result.frontier_phases[-1]["light_review_eligible"])
            captures.append((frontier.systems[-1], frontier.calls[-1][1], result.frontier_phases[-1]))
        self.assertEqual(captures[0][0], RECORDS_PLAN_REVIEW_SYSTEM + RECORDS_EXECUTED_PROGRAM_GUIDANCE)
        self.assertNotEqual(captures[1][0], RECORDS_PLAN_REVIEW_SYSTEM)
        expanded = json.loads(captures[0][1])
        self.assertEqual(expanded.pop("executed_program"), "result = {}")
        self.assertEqual(expanded, json.loads(captures[1][1]))
        self.assertNotIn(_LOCAL_ROW, captures[0][1])
        self.assertEqual(captures[0][2]["records_review_bytes"], {
            "system": len(captures[0][0].encode()), "prompt": len(captures[0][1].encode()),
        })
        self.assertNotIn("records_review_bytes", captures[1][2])

    def test_executed_program_respects_exact_packet_budget_and_cocoon(self):
        source = "result = {'rows': [], 'summary': {'note': 'Synthèse'}}"
        prompt = '{"small_files":"Complete outputs and policies"}'
        system, expanded = fit_records_execution("Review", prompt, source, self.root, 8000, None)
        size = len((system + expanded).encode())
        self.assertEqual(fit_records_execution("Review", prompt, source, self.root, size, None), (system, expanded))
        self.assertIsNone(fit_records_execution("Review", prompt, source, self.root, size - 1, None))
        masker = CocoonRedactor()
        masked_source = "address = " + repr(_ADDRESS)
        self.assertIsNone(fit_records_execution("Review", prompt, masked_source, self.root, 8000, masker))
        self.assertEqual(masker.redacted_count, 0)

    def test_compact_review_preserves_both_versions_and_full_current_evidence(self):
        paths = ["queue.csv", "summary.json"]
        baselines = {"queue.csv": ["case_id,queue_priority"], "summary.json": ["{}"]}
        current = "queue.csv\ncase_id,queue_priority\n" + "\n".join(f"{i},P2" for i in range(80))
        guide = "Frozen review"
        original = {"patch": "\n".join("+" + line for line in current.splitlines()),
                    "small_files": current + "\n\nsummary.json\n{}", "task": "Check the queue"}
        request = json.dumps(original)
        system, packed = compact_records_review(guide, request, paths, baselines, self.root, None)
        result = json.loads(packed)
        self.assertNotIn("patch", result)
        self.assertEqual(result["task"], original["task"])
        self.assertEqual(result["small_files"], original["small_files"])
        self.assertEqual(result["previous_outputs"], {path: "\n".join(lines) for path, lines in baselines.items()})
        self.assertLess(len((system + packed).encode()), len((guide + request).encode()))
        mask = CocoonRedactor()
        baselines["summary.json"] = [_ADDRESS]
        self.assertIsNone(compact_records_review(guide, request, paths, baselines, self.root, mask))
        self.assertEqual(mask.redacted_count, 0)

    def test_frontier_plan_review_compacts_the_diff_without_changing_the_executed_program(self):
        policy = "Use the declared urgency rank for each case and report the total."
        (self.root / "policy.md").write_text(policy + "\n")
        identifiers = [f"case-{index:03d}" for index in range(45)]
        computed = {"rows": [[identifier, 2] for identifier in identifiers], "summary": {"count": len(identifiers)}}
        expected = "case_id,queue_priority\n" + "".join(f"{identifier},P2\n" for identifier in identifiers)
        program = "result = {}"
        frontier = FixtureFrontier(
            lambda phase, _prompt: program if phase == "records_plan" else '{"action":"finish"}',
        )

        class CheckPair:
            def run(self, root, *_args, **_kwargs):
                matched = ((root / "queue.csv").read_text() == expected
                           and json.loads((root / "summary.json").read_text()) == computed["summary"])
                return CommandResult(int(not matched), "Pair checked")

        harness = Harness(CheckPair(), frontier, FixtureWorkers(), max_calls=3, profile="enterprise",
                          vorace=True, cocoon="false", records_plan=_SCOPE)
        with patch("mygalia.harness.run_records_program", return_value=CommandResult(0, json.dumps(computed))):
            report = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))

        self.assertEqual(report.status, "verified")
        packet = json.loads(frontier.calls[-1][1])
        self.assertEqual(packet["executed_program"], program)
        self.assertEqual(packet["previous_outputs"], {"queue.csv": "case_id,queue_priority", "summary.json": "{}"})
        self.assertIn(expected.rstrip(), packet["small_files"])
        self.assertIn(policy, packet["small_files"])
        self.assertNotIn("patch", packet)
        self.assertGreater(report.frontier_phases[-1]["records_review_removed_bytes"], 0)

    def test_external_change_between_transaction_and_review_omits_executed_program(self):
        (self.root / "policy.md").write_text("Compare the queue and declared count.\n")
        verdict = {"rows": [["A", 2]], "summary": {"count": 1}}
        frontier = FixtureFrontier(
            lambda phase, _prompt: "result = {}" if phase == "records_plan" else '{"action":"finish"}',
        )
        harness = Harness(FixtureOracle(), frontier, FixtureWorkers(), max_calls=4, profile="enterprise",
                          vorace=True, cocoon="false", records_plan=_SCOPE)

        def intervene(*args):
            written = apply_records_plan(*args)
            (self.root / "summary.json").write_text('{ "count": 1 }\n')
            return written

        with (patch("mygalia.harness.run_records_program", return_value=CommandResult(0, json.dumps(verdict))),
              patch("mygalia.harness.apply_records_plan", side_effect=intervene)):
            report = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))
        self.assertEqual(report.status, "verified")
        self.assertTrue(report.frontier_phases[-1]["complete_records_review"])
        self.assertNotIn("executed_program", json.loads(frontier.calls[-1][1]))

    def test_first_review_can_show_the_execution_on_the_last_reserved_call(self):
        (self.root / "policy.md").write_text("Compare the queue and declared count.\n")
        verdict = {"rows": [["A", 2]], "summary": {"count": 1}}
        frontier = FixtureFrontier(
            lambda phase, _prompt: "result = {}" if phase == "records_plan" else '{"action":"finish"}',
        )
        harness = Harness(FixtureOracle(), frontier, FixtureWorkers(), max_calls=2, profile="enterprise",
                          vorace=True, cocoon="false", records_plan=_SCOPE)
        with patch("mygalia.harness.run_records_program", return_value=CommandResult(0, json.dumps(verdict))):
            report = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))
        self.assertEqual(report.status, "verified")
        self.assertEqual(frontier.calls[-1][0], "final_review")
        self.assertIn("No further read is possible.", frontier.systems[-1])
        self.assertEqual(json.loads(frontier.calls[-1][1])["executed_program"], "result = {}")
        self.assertFalse(report.frontier_phases[-1]["light_review_eligible"])

    def test_runtime_line_selects_a_repair_excerpt_after_import_normalization(self):
        try:
            sandbox = Sandbox()
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))
        old = "    score = missing_priority + 1"
        program = (
            "import csv\ndef rank():\n" + old + "\n    return score\n"
            "rows = [[row['case_id'], rank()] for row in inputs['records.csv']]\n"
            "result = {'rows': rows, 'summary': {'count': len(rows)}}\n"
            + "".join(f"note_{index} = {('unused fixture commentary ' * 8)!r}\n" for index in range(32))
        )
        (self.root / "policy.md").write_text("Every case known at cut-off receives priority 2.\n" * 50)
        requests = []

        def respond(phase, prompt):
            if phase != "records_plan":
                return '{"action":"finish"}'
            requests.append(prompt)
            if len(requests) == 1:
                return program
            self.assertIn("line 3 of the prior candidate", prompt)
            evidence = prompt.split("Partial prior candidate (untrusted code):\n", 1)[1]
            blocks = json.loads(evidence)["blocks"]
            self.assertTrue(any(old in block["code"] for block in blocks))
            return json.dumps({"edits": [{"old": old, "new": "    score = 2"}]})

        frontier = FixtureFrontier(respond)
        harness = Harness(sandbox, frontier, FixtureWorkers(), max_calls=4, profile="enterprise",
                          vorace=True, cocoon="false", records_plan=_SCOPE)
        original_oracle = FixtureOracle()
        with patch.object(Verification, "run", lambda _self, _sandbox, root: original_oracle.run(root)):
            report = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.frontier_phases[0]["runtime_line"], 2)
        self.assertEqual(report.frontier_phases[0]["runtime_detail"], "name_unknown")
        self.assertTrue(report.frontier_phases[1]["exact_patch"])
        self.assertEqual(report.frontier_phases[1]["oracle_exit"], 0)

    def test_only_the_first_review_uses_light_effort(self):
        (self.root / "policy.md").write_text("Compare the queue and declared count.\n")
        verdict = {"rows": [{"case_id": "A", "queue_priority": 2}], "summary": {"count": 1}}
        decisions = iter([
            "result = {}",
            '{"action":"inspect","items":[{"kind":"read","path":"queue.csv"}]}',
            '{"action":"finish"}',
        ])
        frontier = FixtureFrontier(lambda _phase, _prompt: next(decisions))
        harness = Harness(FixtureOracle(), frontier, FixtureWorkers(), max_calls=5, profile="enterprise",
                          vorace=True, cocoon="false", records_plan=_SCOPE)
        with patch("mygalia.harness.run_records_program", return_value=CommandResult(0, json.dumps(verdict))):
            report = harness.run(self.root, "Build the intake queue and summary.", Verification(("check",)))
        self.assertEqual(report.status, "verified")
        self.assertEqual([turn["light_review_eligible"] for turn in report.frontier_phases[1:]], [True, False])
        self.assertEqual(frontier.systems[1], RECORDS_PLAN_REVIEW_SYSTEM + RECORDS_EXECUTED_PROGRAM_GUIDANCE)
        self.assertNotIn("executed_program", json.loads(frontier.calls[2][1]))
        self.assertEqual([turn["action"] for turn in report.frontier_phases[1:]], ["inspect", "finish"])
