"""Command line entry points for mapping, coding and A/B benchmarking."""

import argparse
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path
import sys

from .bancs.benchmark import benchmark, selected
from .bancs.campaign import checked_pi
from .cocoon import normalize_cocoon_mode, resolve_cocoon
from .draft_plan import parse_draft_plan_scope
from .harness import Harness, Verification
from .bancs.holdout import load_suite
from .ledger import SpendLedger
from .models import Frontier, Rates, ModelError, check_ollama_model
from .modes import PROFILES
from .routing import normalize_strategy
from .pi import PiRunner
from .public_probe import PublicProbe
from .records_plan import parse_records_plan_scope
from .sandbox import Sandbox
from .workers import UPSTREAM, Workers
from .workbook_plan import parse_workbook_plan_scope
from .workbook_program import parse_workbook_program_scope
from .workspace import resolve_root


def decimal(raw):
    try:
        value = Decimal(raw)
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError("Expected a finite nonnegative decimal") from error
    if not value.is_finite() or value < 0:
        raise argparse.ArgumentTypeError("Expected a finite nonnegative decimal")
    return value


def bounded(low, high):
    def parse(raw):
        number = int(raw)
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f"Expected a value between {low} and {high}")
        return number
    return parse


def probe_command(raw):
    try:
        return PublicProbe.from_json(raw)
    except (ValueError, RecursionError) as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def verification_command(raw):
    message = "Verification requires a JSON array of nonempty arguments"
    try:
        command = json.loads(raw)
    except (ValueError, RecursionError):
        raise argparse.ArgumentTypeError(message) from None
    if not isinstance(command, list) or not command or not all(
        isinstance(argument, str) and argument and "\0" not in argument for argument in command
    ):
        raise argparse.ArgumentTypeError(message)
    return tuple(command)


def worker_options(parser):
    parser.add_argument("--worker", choices=("local", "none"), default="local",
                        help="Select local model work or deterministic tools and supervisor only")
    parser.add_argument("--spider", type=Path, default=UPSTREAM / "spider-harness")
    parser.add_argument("--tarantula", type=Path, default=UPSTREAM / "spider-harness-tarantula-v2")
    parser.add_argument("--worker-model", default="qwen3:8b")
    parser.add_argument("--repair-model", help="Installed Ollama model for Tarantula repairs")
    parser.add_argument("--probe-steps", type=bounded(1, 32), default=5,
                        help="Initial Tarantula call cap when a distinct repair model is available for a failed check")
    parser.add_argument("--worker-steps", type=bounded(1, 32))
    parser.add_argument("--worker-timeout", type=bounded(10, 600))
    parser.add_argument("--worker-context", type=bounded(2048, 24_576))


def frontier_options(parser, *, required=True):
    parser.add_argument("--provider", choices=("openai", "anthropic", "ollama"), required=required)
    parser.add_argument("--model", required=required)
    parser.add_argument("--usd-cap", type=decimal, default=Decimal(0))
    parser.add_argument("--price-in", type=decimal)
    parser.add_argument("--price-out", type=decimal)
    parser.add_argument("--price-cached", type=decimal)
    parser.add_argument("--price-cache-write", type=decimal)
    parser.add_argument("--budget-ledger", type=Path, help="Shared Claude spend ledger")
    parser.add_argument("--total-usd-cap", type=decimal, help="Cumulative USD cap in the shared ledger")
    parser.add_argument("--frontier-calls", type=bounded(1, 50))
    parser.add_argument("--frontier-input-bytes", type=bounded(1800, 12000))
    parser.add_argument("--frontier-output-tokens", type=bounded(256, 4096))
    parser.add_argument("--frontier-timeout", type=bounded(5, 180), default=75)


def mode_options(parser):
    parser.add_argument("--mutant", action="store_true", help="Let Mutant teach the local model general methods")
    strategy = parser.add_mutually_exclusive_group()
    strategy.add_argument("--thorough", dest="vorace", action="store_true", help="More reading and review by the cloud model")
    strategy.add_argument("--strategy", dest="strategy", type=normalize_strategy, default=None,
                          help="Execution budget: frugal, auto or thorough")
    strategy.add_argument("--frugal", dest="strategy", action="store_const", const="econome",
                          help="Few cloud calls: the local model does the work")
    strategy.add_argument("--adaptive", dest="strategy", action="store_const", const="adaptatif",
                          help="Default: per-task budget plus Mutant")
    strategy.add_argument("--auto", dest="strategy", action="store_const", const="auto",
                          help="Route tasks automatically between econome and vorace")
    parser.add_argument("--cocoon", dest="cocoon", type=normalize_cocoon_mode, default="auto",
                        help="Personal-data masking: auto (default), off, partial, full")
    parser.add_argument("--profile", choices=PROFILES, default="auto",
                        help="Select the coding or enterprise workflow")
    parser.add_argument("--pi-repair", action="store_true",
                        help="Use native Pi for a Vorace repair, including an Auto route, with code and Cocoon false")
    parser.add_argument("--pi-quick-checks", type=bounded(0, 50), default=0, metavar="N",
                        help="Check up to N changed Pi revisions locally before the next model call")
    parser.add_argument("--public-probe", type=probe_command, metavar="JSON_PROBE",
                        help="Try one focused Vorace edit from a trusted read-only probe before Pi or normal repair")
    parser.add_argument("--pi-bin", type=Path, help="Override the local Pi launcher")
    plans = parser.add_mutually_exclusive_group()
    plans.add_argument("--workbook-plan", type=parse_workbook_plan_scope,
                       help="Opt in to a local XLSX/JSON plan in vorace with an independent check")
    plans.add_argument("--workbook-program", type=parse_workbook_program_scope,
                       help="Run a scoped XLSX calculation locally with an independent check")
    plans.add_argument("--records-plan", type=parse_records_plan_scope,
                       help="Run a bounded transformation producing CSV with JSON or an unsent draft")
    parser.add_argument("--records-local-first", action="store_true",
                        help="Try one local program before calling the supervisor for a records plan")
    plans.add_argument("--draft-plan", type=parse_draft_plan_scope,
                       help="Opt in to structured local drafting with an independent check")


def parser():
    cli = argparse.ArgumentParser(prog="mygalia")
    commands = cli.add_subparsers(dest="command", required=True)
    doctor = commands.add_parser("doctor", help="Check isolated tooling and installed local models")
    worker_options(doctor)
    mapping = commands.add_parser("map", help="Run the real Spider graph worker")
    worker_options(mapping)
    mapping.add_argument("--repo", required=True)
    mapping.add_argument("task")
    run = commands.add_parser("run", help="Run Gamma or the frontier-only comparator")
    worker_options(run)
    frontier_options(run, required=False)
    mode_options(run)
    run.add_argument("--repo", required=True)
    run.add_argument("--mode", choices=("gamma", "frontier"), default="gamma")
    run.add_argument("--verify", type=verification_command,
                     help='Trusted verification arguments as JSON, e.g. ["python3","-m","unittest"]')
    run.add_argument("--verify-extra", type=verification_command,
                     help="Run a second trusted JSON command after a passing --verify, within the same timeout")
    run.add_argument("--verify-timeout", type=bounded(1, 300), default=30)
    run.add_argument("--allow-test-edits", action="store_true")
    run.add_argument("--style-file", type=Path, help="Override the persistent local style for this workspace")
    run.add_argument("--frozen-style", dest="frozen_style", type=Path,
                     help="Replay a style learnt by Mutant, without learning more (read-only)")
    run.add_argument("task")
    bench = commands.add_parser("bench", help="Run paired coding or enterprise cases with external oracles")
    worker_options(bench)
    frontier_options(bench)
    mode_options(bench)
    bench.add_argument("--cases", default="all", help="all, stress, hard, enterprise, or comma-separated case IDs")
    bench.add_argument("--suite-dir", type=Path, help="Local holdout suite with a manifest and independent oracles")
    bench.add_argument("--repeat", type=bounded(1, 10), default=1)
    bench.add_argument("--out", type=Path, required=True)
    arms = bench.add_mutually_exclusive_group()
    arms.add_argument("--with-pi", action="store_true", help="Add an installed Pi using the same comparison model")
    arms.add_argument("--gamma-only", action="store_true", help="Run only Gamma and require every case to be verified")
    bench.add_argument("--with-pi-worker", action="store_true",
                       help="Also compare Pi after a bounded pass from the local worker; requires --with-pi")
    bench.add_argument("--pi-worker-on-demand", action="store_true",
                       help="Let Claude call the worker during its native Pi run; requires --with-pi-worker")
    bench.add_argument("--pi-worker-assign-repair", action="store_true",
                       help="Instruct Claude to delegate one repair before editing; requires --pi-worker-on-demand")
    bench.add_argument("--pi-calls", type=bounded(1, 50), help="Override Pi's model call cap")
    bench.add_argument("--frontier-only-calls", type=bounded(1, 50),
                       help="Override the model call cap for the frontier-only comparator")
    return cli


def client(args):
    rates = Rates()
    if args.provider != "ollama":
        if args.usd_cap <= 0 or not args.price_in or not args.price_out:
            raise ValueError("Remote usage requires --usd-cap, --price-in and --price-out (USD per 1M tokens)")
        rates = Rates(args.price_in, args.price_out,
                      args.price_in if args.price_cached is None else args.price_cached,
                      args.price_in if args.price_cache_write is None else args.price_cache_write)
    else:
        check_ollama_model(args.model)
    if bool(args.budget_ledger) != (args.total_usd_cap is not None):
        raise ValueError("Provide both --budget-ledger and --total-usd-cap")
    if args.budget_ledger and args.provider != "anthropic":
        raise ValueError("The shared Claude ledger requires the Anthropic provider")
    ledger = SpendLedger(args.budget_ledger, args.total_usd_cap) if args.budget_ledger else None
    if ledger:
        ledger.report()
    return Frontier(args.provider, args.model, rates=rates, usd_cap=args.usd_cap,
                    input_bytes=args.frontier_input_bytes, output_tokens=args.frontier_output_tokens,
                    timeout=args.frontier_timeout, ledger=ledger)


def configure_limits(args):
    # Without an explicit choice: adaptive when a local worker runs, otherwise frugal.
    if getattr(args, "strategy", "absent") is None:
        local = getattr(args, "worker", "local") == "local" and getattr(args, "mode", "gamma") == "gamma"
        if local and args.command in {"run", "bench"}:
            args.strategy = "auto" if getattr(args, "frozen_style", None) is not None else "adaptatif"
        else:
            args.strategy = "econome"
    if getattr(args, "strategy", None) == "adaptatif":
        args.strategy = "auto"
        args.mutant = True
    if getattr(args, "strategy", None) == "vorace":
        args.vorace = True
    wide = getattr(args, "vorace", False) or getattr(args, "strategy", None) == "auto"
    args.worker_steps = args.worker_steps or (20 if wide else 12)
    args.worker_timeout = args.worker_timeout or (300 if wide else 150)
    args.worker_context = args.worker_context or (12_288 if wide else 8192)
    if args.command in {"run", "bench"}:
        args.frontier_calls = args.frontier_calls or (16 if wide else 10)
        args.frontier_input_bytes = args.frontier_input_bytes or (8000 if wide else 4000)
        args.frontier_output_tokens = args.frontier_output_tokens or (2400 if wide else 1200)


def style_path(root, configured):
    state = Path.home() / ".local" / "state" / "mygalia"
    key = sha256(str(root).encode()).hexdigest()
    path = (configured or state / "styles" / (key + ".json")).expanduser().absolute()
    if path.resolve().is_relative_to(root):
        raise ValueError("The local style file must be outside the editable workspace")
    return path


def emit(result):
    print(json.dumps(result, indent=2, ensure_ascii=False))


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        configure_limits(args)
        offline_audit = (args.command == "run" and args.records_plan is not None
                         and args.records_plan.get("settlement_review") == "audit")
        if args.command == "run" and not offline_audit and (not args.provider or not args.model):
            raise ValueError("A model-assisted run requires --provider and --model")
        if getattr(args, "pi_quick_checks", 0) and not args.pi_repair:
            raise ValueError("--pi-quick-checks requires --pi-repair")
        if getattr(args, "pi_repair", False) and (
            not (args.vorace or args.strategy == "auto") or args.profile != "code"
            or args.cocoon != "false" or args.provider != "anthropic"
            or args.frontier_calls < 3 or args.command == "run"
            and (args.mode != "gamma" or not args.verify or args.allow_test_edits)
        ):
            raise ValueError("--pi-repair requires Anthropic, Vorace or Auto, --profile code, --cocoon false, "
                             "protected tests, an independent check and at least three model calls")
        if getattr(args, "public_probe", None) is not None and (
            not (args.vorace or args.strategy == "auto") or args.profile != "code"
            or args.frontier_calls < 2 or args.command == "run"
            and (args.mode != "gamma" or not args.verify or args.allow_test_edits)
        ):
            raise ValueError("--public-probe requires Vorace or Auto, --profile code, protected tests, "
                             "an independent check and at least two model calls")
        if getattr(args, "records_local_first", False) and args.records_plan is None:
            raise ValueError("--records-local-first requires --records-plan")
        cases = None
        if args.command == "bench":
            if args.with_pi_worker and (not args.with_pi or args.worker != "local"):
                raise ValueError("--with-pi-worker requires --with-pi and --worker local")
            if args.pi_worker_on_demand and (not args.with_pi_worker or args.provider != "anthropic"):
                raise ValueError("--pi-worker-on-demand requires --with-pi-worker and --provider anthropic")
            if args.pi_worker_assign_repair and not args.pi_worker_on_demand:
                raise ValueError("--pi-worker-assign-repair requires --pi-worker-on-demand")
            names = args.cases.split(",")
            cases = (load_suite(args.suite_dir, None if args.cases == "all" else names)
                     if args.suite_dir else selected(names))
        if cases and args.with_pi and any(
            resolve_cocoon(args.cocoon, case.task, case.files, profile=args.profile).mask_frontier
            for case in cases
        ):
            raise ValueError("Pi uses its native tool transport. Use --cocoon false for its synthetic comparisons.")
        root = resolve_root(args.repo) if args.command == "run" else None
        style = None
        if args.command == "run":
            if args.verify_extra and not args.verify:
                raise ValueError("--verify-extra requires --verify")
            if (args.vorace or args.strategy == "auto" or args.mutant or args.style_file) and args.mode != "gamma":
                raise ValueError("Mutant, vorace, auto strategy and local style require Gamma mode")
            if getattr(args, "frozen_style", None) is not None and args.mutant:
                raise ValueError("--frozen-style is used without --mutant")
            if args.style_file and not args.mutant:
                raise ValueError("A local style file requires --mutant")
            if args.records_plan is not None and (args.mode != "gamma" or not args.verify):
                raise ValueError("--records-plan requires Gamma and --verify")
            if args.draft_plan is not None and (args.mode != "gamma" or not args.verify):
                raise ValueError("--draft-plan requires Gamma and --verify")
            if args.workbook_program is not None and (args.mode != "gamma" or not args.verify):
                raise ValueError("--workbook-program requires Gamma and --verify")
            if args.mutant and args.worker == "local":
                style = style_path(root, args.style_file)
        sandbox = Sandbox()
        sandbox.check()
        workers = Workers(sandbox, args.spider, args.tarantula, model=args.worker_model,
                          steps=args.worker_steps, timeout=args.worker_timeout, repair_model=args.repair_model,
                          probe_steps=args.probe_steps, context=args.worker_context)
        if args.command == "map":
            workers.check("spider")
            result = workers.run("spider", resolve_root(args.repo), args.task)
            emit({"worker": result.worker, "seconds": result.seconds, "map": result.data, "error": result.error})
            return int(bool(result.error))
        if not offline_audit and (args.command == "bench" or getattr(args, "mode", "gamma") == "gamma"):
            workers.check("spider")
            if args.worker == "local":
                workers.check("tarantula")
                check_ollama_model(args.worker_model)
                if args.repair_model and args.repair_model != args.worker_model:
                    check_ollama_model(args.repair_model)
        if args.command == "doctor":
            emit({"bubblewrap": sandbox.executable, "workers": {k: str(v) for k, v in workers.paths.items()},
                  "ollama_model": args.worker_model})
            return 0
        frontier = None if offline_audit else client(args)
        repair_runner = None
        if args.pi_repair:
            repair_calls = args.frontier_calls - 2
            repair_runner = PiRunner(sandbox, frontier, calls=repair_calls, pi_bin=args.pi_bin or checked_pi(),
                                     timeout=repair_calls * args.frontier_timeout + 30,
                                     check_after_edit=bool(args.pi_quick_checks),
                                     automatic_check_limit=args.pi_quick_checks)
        harness = Harness(sandbox, frontier, workers, max_calls=args.frontier_calls,
                          test_edits=getattr(args, "allow_test_edits", False),
                          mutant=args.mutant, vorace=args.vorace, style_file=style,
                          frozen_style=getattr(args, "frozen_style", None),
                          cocoon=args.cocoon, profile=args.profile, strategy=args.strategy,
                          workbook_plan=args.workbook_plan, records_plan=args.records_plan, draft_plan=args.draft_plan,
                          workbook_program=args.workbook_program, records_local_first=args.records_local_first,
                          worker_policy=args.worker, pi_repair=repair_runner, public_probe=args.public_probe)
        if args.command == "run":
            check = None
            if args.verify:
                supplemental = Verification(args.verify_extra, timeout=args.verify_timeout) if args.verify_extra else None
                check = Verification(args.verify, timeout=args.verify_timeout, supplemental=supplemental)
            report = harness.run(root, args.task, check, mode=args.mode)
            emit(report.report())
            return 0 if report.status in {"verified", "unverified"} else 1
        pi = None
        if args.with_pi:
            pi_calls = args.pi_calls or (12 if args.vorace or args.strategy == "auto" else args.frontier_calls)
            pi = PiRunner(sandbox, frontier, calls=pi_calls, pi_bin=args.pi_bin,
                          timeout=3 * args.worker_timeout + pi_calls * args.frontier_timeout + 30)
            if args.pi_worker_on_demand:
                pi.delegation_mounts()
        direct_calls = args.frontier_only_calls or (12 if args.vorace or args.strategy == "auto" else None)
        report = benchmark(harness, cases, args.repeat, args.out,
                           lambda msg: print(msg, file=sys.stderr, flush=True),
                           pi=pi, pi_worker=args.with_pi_worker, frontier_only_calls=direct_calls,
                           gamma_only=args.gamma_only, pi_worker_on_demand=args.pi_worker_on_demand,
                           pi_worker_assign_repair=args.pi_worker_assign_repair)
        emit(report)
        if args.gamma_only:
            return 0 if report["all_gamma_runs_verified"] else 1
        return 0 if report["all_planned_runs_recorded"] else 1
    except (ModelError, OSError, RuntimeError, ValueError) as error:
        print(f"mygalia: {error}", file=sys.stderr)
        return 2
