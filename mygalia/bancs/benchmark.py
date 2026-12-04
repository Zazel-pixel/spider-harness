"""Paired, isolated Gamma and frontier-only evaluations."""

from itertools import product
from hashlib import sha256
import json
from decimal import Decimal
from pathlib import Path
from statistics import median
import tempfile

from .corpus import CASES
from ..draft_plan import fixed_draft_matches, prepare_draft_plan
from .enterprise_cases import ENTERPRISE_CASES
from ..harness import Verification
from .hard_cases import HARD_CASES
from .stress import STRESS_CASES
from ..workspace import Workspace


def selected(slugs):
    suites = {"all": CASES, "stress": STRESS_CASES, "hard": HARD_CASES, "enterprise": ENTERPRISE_CASES}
    mapping = {case.slug: (case,) for group in suites.values() for case in group}
    unknown = set(slugs) - mapping.keys() - suites.keys()
    if unknown:
        raise ValueError(f"Unknown benchmark cases: {', '.join(sorted(unknown))}")
    selected_cases = {}
    for name in slugs:
        for case in suites[name] if name in suites else mapping[name]:
            selected_cases.setdefault(case.slug, case)
    return tuple(selected_cases.values())


def compare(rows, expected, modes=("gamma", "frontier"), *, planned_pairs=None):
    by_pair = {}
    assigned_counts = {}
    for mode in modes:
        arm = [row for row in rows if row["mode"] == mode]
        frontier_tokens = sum(row["frontier"]["tokens"] for row in arm)
        worker_tokens = sum(worker_usage(row) for row in arm)
        frontier_uncertain = sum(row["frontier"]["uncertain"] for row in arm)
        worker_uncertain = sum(worker_usage(row, "uncertain") for row in arm)
        total_complete = not (frontier_uncertain or worker_uncertain)
        counted_total = frontier_tokens + worker_tokens
        settled = sum((Decimal(row["frontier"].get("usd", "0")) for row in arm), Decimal(0))
        assigned_counts[mode] = {
            "runs": len(arm),
            "checks_passed": sum(row["oracle_pass"] for row in arm),
            "verified_runs": sum(row["oracle_pass"] and row["status"] == "verified" for row in arm),
            "frontier_tokens": frontier_tokens,
            "local_worker_calls": sum(worker_usage(row, "calls") for row in arm),
            "local_worker_tokens": worker_tokens if not worker_uncertain else None,
            "total_tokens": counted_total if total_complete else None,
            "counted_local_worker_tokens": worker_tokens,
            "counted_total_tokens": counted_total,
            "usage_uncertain": frontier_uncertain,
            "local_worker_usage_uncertain": worker_uncertain,
            "total_tokens_complete": total_complete,
            "usd": str(settled),
        }
        for row in arm:
            by_pair.setdefault((row["case"], row["repeat"]), {})[mode] = row
    full = (len(by_pair) == expected and all(len(pair) == len(modes) for pair in by_pair.values())
            and (planned_pairs is None or by_pair.keys() == planned_pairs)
            and all(arm["runs"] == expected and not arm["usage_uncertain"] for arm in assigned_counts.values()))
    report = {"arms": assigned_counts, "expected_per_arm": expected, "all_planned_runs_recorded": full}
    wins = assigned_counts["gamma"]["verified_runs"]
    gamma_rows = [row for row in rows if row["mode"] == "gamma"]
    task_turns = [
        (row, [turn for turn in row.get("frontier_phases", []) if turn.get("phase") != "routing"])
        for row in gamma_rows
    ]
    report["local_handoff"] = {
        "first_supervision_after_pass": sum(bool(turns) and turns[0].get("phase") in {"work", "review"}
                                            and turns[0].get("check") == "PASS" for _, turns in task_turns),
        "accepted_first_review": sum(
            row["oracle_pass"] and row["status"] == "verified" and len(turns) == 1
            and turns[0].get("phase") == "review" and turns[0].get("action") == "finish"
            for row, turns in task_turns
        ),
    }
    if any(row.get("settings", {}).get("strategy") == "auto" for row in gamma_rows):
        routes = [row["settings"].get("route") or {} for row in gamma_rows]
        router_calls = [turn for row in gamma_rows for turn in row.get("frontier_phases", [])
                        if turn.get("phase") == "routing"]
        report["routing"] = {
            "econome": sum(route.get("mode") == "econome" for route in routes),
            "vorace": sum(route.get("mode") == "vorace" for route in routes),
            "frontier_calls": sum(turn["calls"] for turn in router_calls),
            "frontier_tokens": sum(turn["tokens"] for turn in router_calls),
        }
    if modes == ("gamma",):
        report["all_gamma_runs_verified"] = full and wins == expected
        return report
    matched = []
    matched_total_complete = True
    for pair in by_pair.values():
        if not {"gamma", "frontier"} <= pair.keys():
            continue
        gamma, frontier = pair["gamma"], pair["frontier"]
        if not all(row["oracle_pass"] and row["status"] == "verified" and measured_frontier_usage(row)
                   for row in (gamma, frontier)):
            continue
        if frontier["frontier"]["tokens"] > 0:
            matched.append((gamma["frontier"]["tokens"], worker_usage(gamma), frontier["frontier"]["tokens"]))
            matched_total_complete &= not any(worker_usage(row, "uncertain") for row in (gamma, frontier))
    baseline_tokens = sum(base for _, _, base in matched)
    saving = 1 - sum(gamma for gamma, _, _ in matched) / baseline_tokens if matched else None
    pooled_total = total_median = None
    if matched and matched_total_complete:
        pooled_total = 1 - sum(gamma + worker for gamma, worker, _ in matched) / baseline_tokens
        total_median = median(1 - (gamma + worker) / base for gamma, worker, base in matched)
    pair_median = median(1 - gamma / base for gamma, _, base in matched) if matched else None
    all_pairs_verified = (full and assigned_counts["frontier"]["verified_runs"] == wins == expected
                          and len(matched) == expected)
    report.update({
        "paired_successes": len(matched), "paired_weighted_saving": saving, "paired_median_saving": pair_median,
        "paired_weighted_total_token_saving": pooled_total, "paired_median_total_token_saving": total_median,
        "paired_total_tokens_complete": bool(matched and matched_total_complete),
        "target_met_in_this_sample": bool(all_pairs_verified and saving is not None and saving >= .8),
        "total_token_target_met_in_this_sample": bool(all_pairs_verified and pooled_total is not None and pooled_total >= .8),
    })
    if "pi" in modes:
        report["gamma_vs_pi"] = compare_pi(by_pair, full)
    if "pi_worker" in modes:
        report["pi_worker_vs_pi"] = compare_pi(by_pair, full, candidate_mode="pi_worker")
        report["gamma_vs_pi_worker"] = compare_pi(by_pair, full, baseline_mode="pi_worker")
    return report


def worker_usage(row, field="tokens"):
    return sum(worker["usage"].get(field, 0) for worker in row["workers"])


def measured_frontier_usage(row):
    usage = row["frontier"]
    if usage["uncertain"]:
        return False
    if usage["calls"]:
        return True
    return (row["mode"] == "gamma" and usage["tokens"] == 0 and row.get("settlement_review") == "audit"
            and type(row.get("local_audit_pass")) is bool)


def compare_pi(by_pair, full, *, candidate_mode="gamma", baseline_mode="pi"):
    candidate_only = f"{candidate_mode}_only"
    baseline_only = f"{baseline_mode}_only"
    outcomes = {(True, True): "both", (True, False): candidate_only,
                (False, True): baseline_only, (False, False): "neither"}
    results = dict.fromkeys(outcomes.values(), 0)
    oracle_results = results.copy()
    candidate_tokens = baseline_tokens = candidate_total = baseline_total = 0
    candidate_seconds = baseline_seconds = 0.0
    paired_total_complete = True
    usable = 0
    bridge_input_limited = 0
    limits = {candidate_mode: 0, baseline_mode: 0}
    for pair in by_pair.values():
        if not limits.keys() <= pair.keys():
            continue
        candidate, baseline = pair[candidate_mode], pair[baseline_mode]
        limited = [mode for mode in limits if mode in {"pi", "pi_worker"}
                   and (pair[mode].get("native_termination") or {}).get("limit_reason") == "bridge_input_bytes"]
        if limited:
            for mode in limited:
                limits[mode] += 1
            bridge_input_limited += 1
            continue
        if not all(measured_frontier_usage(row) for row in (candidate, baseline)):
            continue
        usable += 1
        oracle_results[outcomes[candidate["oracle_pass"], baseline["oracle_pass"]]] += 1
        outcome = outcomes[tuple(row["oracle_pass"] and row["status"] == "verified"
                                 for row in (candidate, baseline))]
        results[outcome] += 1
        if outcome == "both":
            candidate_tokens += candidate["frontier"]["tokens"]
            candidate_total += candidate["frontier"]["tokens"] + worker_usage(candidate)
            baseline_tokens += baseline["frontier"]["tokens"]
            baseline_total += baseline["frontier"]["tokens"] + worker_usage(baseline)
            candidate_seconds += candidate["seconds"]
            baseline_seconds += baseline["seconds"]
            paired_total_complete &= not any(worker_usage(row, "uncertain") for row in (candidate, baseline))
    complete_comparison = full and usable == len(by_pair)
    complete_totals = bool(results["both"] and paired_total_complete)
    report = {
        **results, "comparable_pairs": usable, "bridge_input_limited": bridge_input_limited,
        "pi_verification_basis": "native_end_and_independent_check",
        "oracle_results": oracle_results,
        "supervision_token_saving": 1 - candidate_tokens / baseline_tokens if baseline_tokens else None,
        "total_tokens_complete": complete_totals,
        "total_token_saving": 1 - candidate_total / baseline_total if baseline_total and paired_total_complete else None,
        "elapsed_time_saving": 1 - candidate_seconds / baseline_seconds if baseline_seconds else None,
        "higher_verified_success_in_sample": complete_comparison and results[candidate_only] > results[baseline_only],
        "higher_oracle_success_in_sample": complete_comparison and oracle_results[candidate_only] > oracle_results[baseline_only],
    }
    if "pi_worker" in limits:
        report["bridge_input_limited_by_arm"] = limits
        report["paired_supervision_tokens"] = {candidate_mode: candidate_tokens, baseline_mode: baseline_tokens}
        report["paired_total_tokens"] = {candidate_mode: candidate_total if complete_totals else None,
                                         baseline_mode: baseline_total if complete_totals else None}
    return report


def setup(case, destination):
    project = destination / "repo"
    project.mkdir()
    for name, content in case.sources().items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    oracle = destination / "check.py"
    oracle.write_text(case.oracle(), encoding="utf-8")
    return project, Verification(("/usr/bin/python3", "-BI", "/oracle/check.py"),
                                 mounts=((oracle, "/oracle/check.py"),))


def benchmark(harness, cases, repeats, output, notify, *, pi=None, frontier_only_calls=None, gamma_only=False,
              pi_worker=False, pi_worker_on_demand=False, pi_worker_assign_repair=False):
    if gamma_only and pi is not None:
        raise ValueError("Gamma-only verification cannot include Pi")
    worker_policy = getattr(harness, "worker_policy", "local")
    if pi_worker and (pi is None or worker_policy != "local" or not callable(getattr(pi, "run_with_worker", None))):
        raise ValueError("Pi with local worker requires Pi and the local worker policy")
    if pi_worker_on_demand and (not pi_worker or not callable(getattr(pi, "run_on_demand", None))):
        raise ValueError("On-demand delegation requires Pi with a local worker")
    if pi_worker_assign_repair and not pi_worker_on_demand:
        raise ValueError("A required repair assignment needs on-demand delegation")
    cases = tuple(cases)
    rows = []
    arms = ("gamma",) if gamma_only else ("gamma", "frontier")
    if pi:
        arms += ("pi",)
    if pi_worker:
        arms += ("pi_worker",)
    schedule = tuple(product(range(1, repeats + 1), cases))
    records_plan = getattr(harness, "records_plan", None)
    draft_plan = getattr(harness, "draft_plan", None)
    workbook_program = getattr(harness, "workbook_program", None)
    declared_scope = scope_kind = ""
    task_suffix = ""
    projection_instruction = ""
    if draft_plan and any("where" in selector for selector in draft_plan.get("fixed_sections", {}).values()):
        projection_instruction = ("Render each fixed section as declared, using the matching CSV row "
                                  "and template for a CSV section:")
    if records_plan is not None and "allocation" in records_plan:
        scope, scope_kind = records_plan, "records_allocation"
        caption = "Operator-declared allocation scope for all arms:"
    elif records_plan is not None and "payout" in records_plan:
        scope, scope_kind = records_plan, "records_payout"
        caption = "Operator-declared payout calculation scope for all arms:"
    elif records_plan is not None and "settlement" in records_plan:
        scope, scope_kind = records_plan, "records_settlement"
        caption = "Operator-declared settlement scope for all arms:"
    elif draft_plan is not None and draft_plan.get("recipient_source"):
        scope, scope_kind = draft_plan, "draft_fixed_headers"
        caption = ("Operator-declared draft scope for all arms. Use the single case-linked address in recipient_source. "
                   + (projection_instruction or "Insert the matching source line verbatim for any fixed section:"))
    elif draft_plan is not None and draft_plan.get("fixed_sections"):
        scope, scope_kind = draft_plan, "draft_fixed_sections"
        caption = ("Operator-declared draft scope for all arms. "
                   + (projection_instruction or "Insert the matching source line verbatim for each fixed section:"))
    elif workbook_program is not None and workbook_program.get("reconciliation") is not None:
        scope, scope_kind = workbook_program, "workbook_reconciliation"
        caption = "Operator-declared workbook reconciliation scope for all arms:"
    if scope_kind:
        if scope_kind in {"draft_fixed_sections", "draft_fixed_headers"}:
            scope = {key: value for key, value in scope.items() if key != "oracle_assertions"}
        declared_scope = json.dumps(scope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if not gamma_only:
            task_suffix = "\n\n" + caption + "\n" + declared_scope
            if any(len((case.task + task_suffix).encode()) > 6000 for _, case in schedule):
                raise ValueError("Case task and shared scope exceed 6000 UTF-8 bytes")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as log:
        for index, (attempt, case) in enumerate(schedule):
            case_index = index % len(cases)
            offset = (case_index + attempt - 1) % len(arms)
            modes = arms[offset:] + arms[:offset]
            task = case.task + task_suffix
            for mode in modes:
                settings = harness.frontier
                if settings.stopped and (mode != "pi" or settings.provider != "ollama"):
                    continue
                with tempfile.TemporaryDirectory(prefix="gamma-benchmark-") as directory:
                    root, oracle = setup(case, Path(directory))
                    fixed_draft = None
                    if scope_kind in {"draft_fixed_sections", "draft_fixed_headers"}:
                        fixed_draft = prepare_draft_plan(Workspace(root), draft_plan, case.task)
                        if not (fixed_draft.fixed_sections or fixed_draft.fixed_headers):
                            fixed_draft = None
                    initial = oracle.run(harness.sandbox, root)
                    if initial.code != 1 or "AssertionError" not in initial.output:
                        raise RuntimeError(f"Baseline fixture {case.slug} must fail with an assertion: {initial}")
                    notify(f"{case.slug} · {attempt}/{repeats} · {mode}")
                    if mode == "pi":
                        result = pi.run(root, task, oracle, initial)
                    elif mode == "pi_worker":
                        if pi_worker_on_demand:
                            result = pi.run_on_demand(root, task, oracle, initial, harness.workers,
                                                      assign_repair=pi_worker_assign_repair)
                        else:
                            result = pi.run_with_worker(root, task, oracle, initial, harness.workers)
                    else:
                        max_calls = frontier_only_calls if mode == "frontier" else None
                        result = harness.run(root, task, oracle, mode=mode, max_calls=max_calls)
                    fresh = oracle.run(harness.sandbox, root)
                    clause_pass = fixed_draft is None or fixed_draft_matches(Workspace(root), fixed_draft)
                    row = {**result.report(), "case": case.slug, "repeat": attempt,
                           "oracle_pass": fresh.code == 0 and clause_pass}
                    if row.get("settings", {}).get("settlement_review") == "audit":
                        row.update(settlement_review="audit", local_audit_pass=result.status == "verified")
                    if fixed_draft is not None:
                        row["fixed_draft_pass"] = clause_pass
                    rows.append(row)
                    log.write(json.dumps(row, ensure_ascii=False) + "\n")
                    log.flush()
                    notify(f"{case.slug} · {mode} · {result.status} · {row['frontier']['tokens']} frontier tokens")
                    if mode != "pi" and (
                        result.status == "provider_error" or result.status == "budget" and not row["frontier"]["calls"]
                        or mode == "pi_worker" and row["frontier"]["uncertain"]
                    ):
                        settings.stopped = True
        planned_pairs = {(case.slug, attempt) for attempt, case in schedule}
        report = compare(rows, len(schedule), arms, planned_pairs=planned_pairs)
        report.update({
            "provider": harness.frontier.provider, "model": harness.frontier.model,
            "usage": harness.frontier.usage.report(),
            "configuration": {
                "cases": [case.slug for case in cases], "repeats": repeats,
                "frontier_calls_per_run": harness.max_calls,
                "frontier_only_calls": frontier_only_calls or harness.max_calls,
                "frontier_input_bytes": harness.frontier.input_bytes,
                "frontier_output_tokens": harness.frontier.output_tokens,
                "usd_cap": str(harness.frontier.usd_cap),
                "worker_model": harness.workers.model, "worker_steps": harness.workers.steps,
                "worker_policy": worker_policy,
                "worker_timeout": harness.workers.timeout,
                "worker_context": getattr(harness.workers, "context", None),
                "repair_model": harness.workers.repair_model,
                "probe_steps": harness.workers.probe_steps,
                "worker_paths": {name: str(path) for name, path in harness.workers.paths.items()},
                "profile": getattr(harness, "profile", "auto"),
                "cocoon": getattr(harness, "cocoon", "false"),
                "mutant": worker_policy == "local" and getattr(harness, "mutant", False),
                "vorace": getattr(harness, "vorace", False),
                "strategy": getattr(harness, "strategy", "econome"),
                "records_plan": records_plan is not None,
                "records_local_first": worker_policy == "local" and getattr(harness, "records_local_first", False),
                "draft_plan": draft_plan is not None,
                "workbook_program": getattr(harness, "workbook_program", None) is not None,
            },
        })
        if scope_kind:
            report["configuration"][scope_kind] = {
                "scope_sha256": sha256(declared_scope.encode()).hexdigest(),
                "shared_with_all_arms": bool(task_suffix),
            }
        if draft_plan is not None and draft_plan.get("oracle_assertions"):
            report["configuration"]["draft_oracle_assertions"] = True
        ledger = getattr(harness.frontier, "ledger", None)
        if ledger:
            report["shared_budget"] = ledger.report()
        if pi:
            report["configuration"]["pi"] = {"version": pi.version, "launcher": str(pi.pi),
                                             "model_calls": pi.calls, "timeout": pi.timeout,
                                             "context_window": pi.context}
        if (repair := getattr(harness, "pi_repair", None)) is not None:
            report["configuration"]["pi_repair"] = {"version": repair.version, "launcher": str(repair.pi),
                                                     "model_calls": repair.calls, "timeout": repair.timeout,
                                                     "reserved_gamma_calls": 2}
        if getattr(harness, "public_probe", None) is not None:
            report["configuration"]["public_probe"] = True
        if pi_worker:
            report["configuration"]["pi_worker"] = {"worker_model": harness.workers.model,
                                                     "worker_policy": worker_policy,
                                                     "trigger": "native_tool" if pi_worker_on_demand else "prepass",
                                                     "assign_repair": pi_worker_assign_repair}
        log.write(json.dumps({"summary": report}, ensure_ascii=False) + "\n")
    return report
