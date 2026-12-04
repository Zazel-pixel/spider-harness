from decimal import Decimal
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from mygalia.bancs.benchmark import selected
from mygalia.cli import configure_limits, parser
from mygalia.cocoon import CocoonRedactor
from mygalia.harness import Harness, Verification, work_verification
from mygalia.ledger import SpendLedger, SpendLimit
from mygalia.models import BudgetExhausted, Frontier, ModelError, Rates, Usage
from mygalia.routing import RouteDecision
from mygalia.sandbox import CommandResult
from mygalia.workers import OllamaBridge, WorkerReport


class FixtureCheck:
    def run(self, root, *_args, **_kwargs):
        fixed = (root / "app.py").read_text().startswith("value = 2")
        return CommandResult(int(not fixed), "value is still one" if not fixed else "")


class FixtureFrontier:
    input_bytes = 4000

    def __init__(self, actions):
        self.usage = Usage()
        self.actions = iter(actions)
        self.calls = []

    def call(self, system, prompt, *, phase, **_kwargs):
        packet = json.loads(prompt)
        self.calls.append((phase, packet))
        self.usage.calls += 1
        self.usage.input += len(prompt)
        next_action = next(self.actions)
        return json.dumps(next_action(packet) if callable(next_action) else next_action)


class FixtureWorkers:
    def __init__(self):
        self.calls = []

    def run(self, worker, root, instruction, *, repair=False, expected_style=None, **_kwargs):
        self.calls.append((worker, instruction))
        if worker == "spider":
            return WorkerReport(worker, 0, {"files": ["app.py"], "links": []}, Usage())
        if repair:
            (root / "app.py").write_text("value = 2\n")
        return WorkerReport(worker, 0, {}, Usage(),
                            style_reply_observed=bool(expected_style and expected_style in instruction))


class WorkflowModeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.root = self.parent / "repo"
        self.root.mkdir()
        (self.root / "app.py").write_text("value = 1\n")

    def test_mutant_sets_or_clears_style_and_refreshes_spider_before_retry(self):
        location = self.parent / "style.json"
        guidance = "Trace each caller before changing an interface."
        for operation, action, saved in (
            ("set", {"action": "mutate", "operation": "set", "style": guidance}, guidance),
            ("clear", {"action": "mutate", "operation": "clear"}, ""),
        ):
            with self.subTest(operation=operation):
                (self.root / "app.py").write_text("value = 1\n")
                frontier = FixtureFrontier([action, {"action": "finish"}])
                workers = FixtureWorkers()
                report = Harness(FixtureCheck(), frontier, workers, max_calls=3, mutant=True,
                                 style_file=location).run(
                    self.root, "Set value to two", Verification(("verify",)),
                )
                self.assertEqual(report.status, "verified")
                self.assertEqual(report.settings["style_changes"], [operation])
                self.assertEqual(json.loads(location.read_text())["style"], saved)
                self.assertEqual([worker for worker, _ in workers.calls],
                                 ["spider", "tarantula", "spider", "tarantula"])
                self.assertIn("Updated Spider map", workers.calls[-1][1])
                self.assertEqual(guidance in workers.calls[-1][1], operation == "set")
                self.assertEqual(frontier.calls[0][0], "mutant_work")

    def test_stage_invalidation_work_packet_can_keep_all_five_spider_sources(self):
        case, = selected(["stage-invalidation"])
        sources = case.sources()
        mapped = ["stages/invalidate.py", "stages/order.py", "buildplan/queue.py", "stages/closure.py", "buildplan/report.py"]
        for path, source in sources.items():
            file = self.root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)

        number, assertion = next((index, line) for index, line in enumerate(case.oracle().splitlines(), 1)
                                 if line.startswith("assert queue("))
        frame = f'  File "/oracle/check.py", line {number}, in <module>\n'
        failure = ("Traceback (most recent call last):\n" + frame + f"    {assertion}\n"
                   + "           " + "^" * 67 + "\nAssertionError\n")

        class RecordedCheck:
            def run(self, *_args, **_kwargs):
                return CommandResult(1, failure)

        class RecordedWorkers:
            repair_model = "fixture"

            def run(self, worker, root, instruction, *, repair=False, **_kwargs):
                if worker == "spider":
                    links = [["buildplan/queue.py", path] for path in mapped if path.startswith("stages/")]
                    return WorkerReport(worker, 0, {"files": mapped, "links": links}, Usage())
                return WorkerReport(worker, 0, {}, Usage(), error="Command timed out" if repair else "")

        class PacketFrontier(FixtureFrontier):
            def call(self, system, prompt, **kwargs):
                self.request_bytes = len(system.encode()) + len(prompt.encode())
                return super().call(system, prompt, **kwargs)

        complete_sources = "\n\n".join(f"{path}\n{sources[path]}" for path in mapped)
        for cap, calls, complete in ((4000, 10, True), (3800, 2, False)):
            with self.subTest(cap=cap):
                frontier = PacketFrontier([{"action": "stop"}])
                frontier.input_bytes = cap
                report = Harness(RecordedCheck(), frontier, RecordedWorkers(), max_calls=calls,
                                 mutant=True, cocoon="false", profile="code").run(
                    self.root, case.task, Verification(("verify",)),
                )
                phase, packet = frontier.calls[0]
                self.assertLessEqual(frontier.request_bytes, cap)
                self.assertEqual(packet["task"], case.task)
                self.assertEqual(packet["verification"], frame + f"    {assertion}\nAssertionError\n")
                self.assertEqual(report.verification["output"], failure)
                self.assertEqual(packet["small_files"] == complete_sources, complete)
                self.assertEqual(phase, "mutant_work")

    def test_work_verification_preserves_actual_assertion_values_and_ordinary_output(self):
        detail = '  File "test.py", line 3\n    assert value == 4\nAssertionError: got 9, expected 4\n'
        presentation = ("Traceback (most recent call last):\n" + detail.replace("AssertionError:",
                        "      ~~~~~^^\nAssertionError:"))
        self.assertEqual(work_verification(presentation), detail)
        ordinary = "Build failed\n      ^^^^^\nRead the reported values.\n"
        self.assertEqual(work_verification(ordinary), ordinary)

    def test_complete_source_view_moves_gamma_out_of_a_read_only_loop(self):
        helper = self.root / "helper.py"
        helper.write_text("LIMIT = 2\n")

        class CompleteMapWorkers(FixtureWorkers):
            def run(self, worker, root, instruction, **kwargs):
                result = super().run(worker, root, instruction, **kwargs)
                if worker == "spider":
                    result.data["files"].append(helper.name)
                return result

        actions = [
            {"action": "inspect", "items": [{"kind": "read", "path": "app.py"}]},
            {"action": "inspect", "items": [{"kind": "read", "path": helper.name}]},
            {"action": "change", "items": [{"path": "app.py", "old": "value = 1", "new": "value = 2"}]},
            {"action": "finish"},
        ]
        frontier = FixtureFrontier(actions)
        report = Harness(FixtureCheck(), frontier, CompleteMapWorkers(), max_calls=8, profile="code").run(
            self.root, "Set value to two", Verification(("verify",)),
        )
        self.assertEqual(report.status, "verified")
        self.assertEqual([phase for phase, _ in frontier.calls], ["work", "work", "recovery", "review"])
        self.assertIn("helper.py\nLIMIT = 2", frontier.calls[2][1]["small_files"])

    def test_frontier_receives_masked_enterprise_data_and_edits_restore_literal(self):
        address = "claire@example.org"

        def edit(packet):
            token = packet["task"].rsplit(" ", 1)[-1]
            self.assertNotEqual(token, address)
            self.assertNotIn(address, json.dumps(packet))
            return {"action": "change", "items": [
                {"path": "app.py", "old": "value = 1", "new": f"value = 2\n# {token}"},
            ]}

        frontier = FixtureFrontier([edit, {"action": "finish"}])
        report = Harness(FixtureCheck(), frontier, FixtureWorkers(), max_calls=2,
                         cocoon="auto", profile="enterprise").run(
            self.root, f"Prepare the draft for {address}", Verification(("verify",)), mode="frontier",
        )
        self.assertEqual(report.status, "verified")
        self.assertIn(address, (self.root / "app.py").read_text())
        self.assertNotIn(address, json.dumps(frontier.calls))
        self.assertEqual(report.settings["cocoon"]["effective_mode"], "partial")

    def test_prelearned_table_name_stays_masked_after_worker_changes_its_header(self):
        name = "Maëlle Sornet"
        table = self.root / "staff.csv"
        table.write_text(f"Nom complet,service\n{name},Données\n", encoding="utf-8")

        class RewriteWorkers(FixtureWorkers):
            def run(self, worker, root, instruction, **options):
                result = super().run(worker, root, instruction, **options)
                if worker == "tarantula":
                    table.write_text(f"Contact,service\n{name},Données\n", encoding="utf-8")
                    (root / "app.py").write_text(f"value = 2\n# {name}\n", encoding="utf-8")
                return result

        frontier = FixtureFrontier([{"action": "finish"}])
        report = Harness(FixtureCheck(), frontier, RewriteWorkers(), max_calls=2, profile="enterprise",
                         cocoon="partial").run(self.root, "Prepare a report using staff.csv.", Verification(("verify",)))
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.settings["learned_table_names"], 1)
        self.assertNotIn(name, json.dumps(frontier.calls, ensure_ascii=False))
        self.assertIn("__COCOON_", json.dumps(frontier.calls))
        self.assertIn(name, table.read_text())

    def test_full_cocoon_masks_ollama_payload_and_restores_its_reply(self):
        address = "dana@example.org"
        captured = []

        def reply(_url, payload, **_kwargs):
            captured.append(payload)
            token = payload["messages"][0]["content"].rsplit(" ", 1)[-1]
            return {"prompt_eval_count": 45, "eval_count": 2, "message": {"content": token}}

        with patch("socketserver.UnixStreamServer.__init__", return_value=None):
            bridge = OllamaBridge(self.parent / "ollama.sock", model="fixture", calls=1, context=8192,
                                  output=1200, timeout=1, masker=CocoonRedactor())
        with patch("mygalia.workers.http_json", side_effect=reply):
            result = bridge.dispatch({
                "messages": [{"role": "user", "content": f"Draft for {address}"}],
                "format": {"description": f"Recipient {address}"},
            })
        self.assertNotIn(address, json.dumps(captured))
        self.assertEqual(result["message"]["content"], address)

    def test_cli_profiles_preserve_explicit_limits_and_benchmark_suites(self):
        cli = parser()
        args = cli.parse_args(["bench", "--mutant", "--thorough", "--cocoon", "partial",
                               "--provider", "ollama", "--model", "fixture", "--out", "test.jsonl",
                               "--frontier-calls", "8"])
        configure_limits(args)
        self.assertTrue(args.mutant and args.vorace)
        self.assertEqual(args.cocoon, "partial")
        self.assertEqual(args.frontier_calls, 8)
        self.assertEqual(args.frontier_input_bytes, 8000)
        self.assertEqual(len(selected(["hard", "enterprise"])), 15)

    def test_auto_routes_locally_or_with_one_masked_counted_request(self):
        class LocalSuccess(FixtureWorkers):
            def run(self, worker, root, instruction, **kwargs):
                result = super().run(worker, root, instruction, **kwargs)
                if worker == "tarantula":
                    (root / "app.py").write_text("value = 2\n")
                return result

        for selected in ("econome", "vorace"):
            with self.subTest(selected=selected):
                (self.root / "app.py").write_text("value = 1\n")
                address = "pat@example.org"
                decisions = [{"action": "finish"}]
                local = RouteDecision("econome", "local", "A small edit")
                if selected == "vorace":
                    local = None
                    decisions.insert(0, {"mode": "vorace", "reason": "Cross-module behavior"})
                frontier = FixtureFrontier(decisions)
                frontier.input_bytes = 8000
                with patch("mygalia.harness.choose_local_route", return_value=local):
                    report = Harness(FixtureCheck(), frontier, LocalSuccess(), max_calls=16,
                                     strategy="auto", cocoon="partial", profile="enterprise").run(
                        self.root, f"Prepare the output for {address}", Verification(("verify",)),
                    )
                self.assertEqual(report.status, "verified")
                self.assertEqual(report.settings["route"]["mode"], selected)
                self.assertEqual(report.frontier["calls"], 2 if selected == "vorace" else 1)
                self.assertEqual(sum(turn["calls"] for turn in report.frontier_phases), report.frontier["calls"])
                self.assertNotIn(address, json.dumps(frontier.calls))
                if selected == "vorace":
                    self.assertEqual([phase for phase, _ in frontier.calls], ["route", "review"])
                    self.assertEqual(report.frontier_phases[0]["phase"], "routing")

    def test_auto_pi_repair_only_runs_for_vorace_with_two_calls_reserved(self):
        change = {"action": "change", "items": [
            {"path": "app.py", "old": "value = 1", "new": "value = 2"},
        ]}
        for route, max_calls, pi_calls in (("econome", 6, 0), ("vorace", 6, 3), ("vorace", 3, 0)):
            with self.subTest(route=route, max_calls=max_calls):
                app = self.root / "app.py"
                app.write_text("value = 1\n")
                actions = [{"mode": route, "reason": "Fixture decision"}]
                if not pi_calls:
                    actions.append(change)
                actions.append({"action": "finish"})
                frontier = FixtureFrontier(actions)
                frontier.provider = "anthropic"
                frontier.input_bytes = 8000
                frontier.output_tokens = 4096

                def repair(root, _task, _verifier, initial, *, calls, output_tokens):
                    self.assertEqual(initial.code, 1)
                    (root / "app.py").write_text("value = 2\n")
                    frontier.usage.calls += calls
                    return SimpleNamespace(status="handoff", native_termination={})

                pi = SimpleNamespace(frontier=frontier, version="fixture", repair=Mock(side_effect=repair))
                with patch("mygalia.harness.choose_local_route", return_value=None):
                    report = Harness(FixtureCheck(), frontier, FixtureWorkers(), max_calls=max_calls,
                                     strategy="auto", profile="code", worker_policy="none", pi_repair=pi).run(
                        self.root, "Update the application's default value.", Verification(("verify",)),
                    )

                self.assertEqual(report.status, "verified")
                self.assertEqual(report.settings["route"]["mode"], route)
                self.assertEqual(report.verification["code"], 0)
                self.assertEqual(report.frontier["calls"], len(frontier.calls) + pi_calls)
                self.assertLessEqual(report.frontier["calls"], max_calls)
                self.assertEqual(frontier.output_tokens, 4096)
                if pi_calls:
                    pi.repair.assert_called_once()
                    self.assertEqual(pi.repair.call_args.kwargs, {"calls": pi_calls, "output_tokens": 2400})
                    self.assertEqual([turn["phase"] for turn in report.frontier_phases],
                                     ["routing", "pi_repair", "review"])
                else:
                    pi.repair.assert_not_called()
                    self.assertNotIn("pi_repair", [turn["phase"] for turn in report.frontier_phases])

    def test_auto_alias_preserves_an_explicit_upper_limit(self):
        invocation = ["bench", "--frontier-calls", "4", "--provider", "ollama",
                      "--model", "fixture", "--out", "test.jsonl"]
        for variant in (("--auto",), ("--strategy", "auto"), ("--strategy", "auto")):
            with self.subTest(variant=variant):
                args = parser().parse_args([*invocation, *variant])
                configure_limits(args)
                self.assertEqual(args.strategy, "auto")
                self.assertEqual(args.frontier_calls, 4)
                self.assertEqual(args.frontier_input_bytes, 8000)
        for variant, expected in (((), "auto"), (("--frugal",), "econome"), (("--strategy", "vorace"), "vorace")):
            with self.subTest(variant=variant):
                args = parser().parse_args([*invocation, *variant])
                configure_limits(args)
                self.assertEqual(args.strategy, expected)
                self.assertEqual(args.vorace, expected == "vorace")

    def test_auto_gives_a_long_intact_task_the_wider_input_budget_without_classification(self):
        task = "Set value to two. " + "Keep the existing contract. " * 120
        frontier = FixtureFrontier([{"action": "change", "items": [
            {"path": "app.py", "old": "value = 1", "new": "value = 2"},
        ]}, {"action": "finish"}])
        frontier.input_bytes = 8000
        report = Harness(FixtureCheck(), frontier, FixtureWorkers(), max_calls=5,
                         strategy="auto", profile="code").run(
            self.root, task, Verification(("verify",)),
        )
        self.assertEqual(report.status, "verified")
        self.assertEqual(report.settings["route"]["mode"], "vorace")
        self.assertEqual(report.settings["route"]["source"], "local")
        self.assertEqual(frontier.calls[0][1]["task"], task)
        self.assertNotIn("route", [phase for phase, _ in frontier.calls])

    def test_auto_route_uses_schema_thinking_cap_and_shared_metering(self):
        ledger = SpendLedger(self.parent / "route.jsonl", "0.01")
        rates = Rates(input=Decimal(".10"), output=Decimal(".50"))
        with patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}):
            frontier = Frontier("anthropic", "claude-haiku-5-5", rates=rates,
                                usd_cap=Decimal(".01"), output_tokens=2400, ledger=ledger)
        body = {"content": [{"type": "text", "text": '{"mode":"econome","reason":"Single change"}'}],
                "usage": {"input_tokens": 78, "output_tokens": 12}}
        with patch("mygalia.models.http_json", return_value=body) as transport:
            response = frontier.call("Classify", '{"task":"Routine update"}', phase="route",
                                     light_review=True, input_bytes=2400, output_tokens=256)
        self.assertIn("Single change", response)
        request = transport.call_args.args[1]
        self.assertEqual(request["max_tokens"], 256)
        self.assertEqual(request["thinking"], {"type": "disabled"})
        self.assertEqual(request["output_config"]["format"]["schema"]["required"], ["mode", "reason"])
        self.assertEqual(frontier.usage.tokens, 90)
        self.assertEqual(Decimal(ledger.report()["charged_usd"]), Decimal("0.0000138"))
        self.assertEqual(Decimal(ledger.report()["reserved_usd"]), 0)

    def test_shared_ledger_reserves_before_the_call_and_releases_known_difference(self):
        location = self.parent / "budget.jsonl"
        one = SpendLedger(location, "0.01")
        two = SpendLedger(location, "0.01")
        first = one.reserve("0.008")
        with self.assertRaises(SpendLimit):
            two.reserve("0.003")
        one.charge(first, "0.001")
        second = two.reserve("0.009")
        self.assertEqual(one.report()["remaining_usd"], "0")
        two.charge(second, "0.002")
        self.assertEqual(one.report()["charged_usd"], "0.003")
        self.assertEqual(one.report()["reserved_usd"], "0")

    def test_frontier_failure_leaves_shared_reservation_and_blocks_overspend(self):
        location = self.parent / "budget.jsonl"
        ledger = SpendLedger(location, "0.00090")
        client = Frontier("ollama", "fixture", rates=Rates(input=Decimal(".10"), output=Decimal(".50")),
                          usd_cap=Decimal("1"), ledger=ledger)

        def fail():
            raise ModelError("Missing usage")

        with self.assertRaises(ModelError):
            client.account(400, fail)
        self.assertGreater(Decimal(ledger.report()["reserved_usd"]), 0)
        next_client = Frontier("ollama", "fixture", rates=client.rates, usd_cap=Decimal(1), ledger=ledger)
        with patch("mygalia.models.http_json") as transport:
            with self.assertRaises(BudgetExhausted):
                next_client.call("system", "prompt")
            transport.assert_not_called()
