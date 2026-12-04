"""Run three isolated, metered Haiku comparisons after one vault unlock."""

import argparse
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from zoneinfo import ZoneInfo

from .benchmark import compare, selected, worker_usage
from .holdout import load_suite
from ..ledger import SpendLedger


PROJECT = Path(__file__).resolve().parents[2]
RESULTS = Path("results")
LEDGER = RESULTS / "campaign-budget.jsonl"
MODEL = "claude-haiku-5-5"
PI_VERSION = "1.7.0"
GLOBAL_CAP = Decimal("50")
REPORT_TZ = ZoneInfo("Europe/Paris")
ARMS = ("gamma", "frontier", "pi")
AUDITED_PRESETS = {"paired", "sealed", "auto-holdout"}
SCREEN_HARD = ("stage-invalidation", "batch-apportionment", "revision-overlay")
SCREEN_ENTERPRISE = ("biz-customer-email", "biz-ledger-reconciliation", "biz-claims-triage")
DIAGNOSTIC_HARD = ("stage-invalidation",)
DIAGNOSTIC_ENTERPRISE = ("biz-customer-email", "biz-claims-triage", "biz-xlsx-budget")
VALIDATION_CODE = ("parcel-routing", "unicode-phrase-index")
VALIDATION_ENTERPRISE = ("biz-ledger-reconciliation", "biz-claims-triage", "biz-customer-email")
OUTPUT_TOKENS = 4096
WORKER_MODEL = "qwen3:8b"
REPAIR_MODEL = "qwen3.8-coder390-fable:iq4xs"


@dataclass(frozen=True)
class BenchLimits:
    calls: int
    input_bytes: int
    output_tokens: int
    worker_steps: int
    worker_timeout: int
    worker_context: int
    worker_model: str = WORKER_MODEL
    repair_model: str | None = None


@dataclass(frozen=True)
class Series:
    slug: str
    title: str
    profile: str
    cases: tuple[str, ...]
    cap: Decimal
    strategy: str = "econome"
    suite_dir: Path | None = None
    comparator_calls: int = 12
    limits: BenchLimits | None = None
    plan_option: tuple[str, str] | None = None
    records_local_first: bool = False
    repeats: int = 1
    worker_model: str | None = None
    worker: str = "local"

    def expected_pairs(self):
        return tuple((case, attempt) for case in self.cases for attempt in range(1, self.repeats + 1))


@dataclass
class Result:
    started: str
    ended: str
    returncode: int
    rows: int
    summary: dict | None
    complete: bool
    budget: dict | None


def paired_series(*, records_local_first=False):
    fixtures = PROJECT / "fixtures"
    mail = fixtures / "paired-holdout-01"
    finance = fixtures / "records-holdout-01"
    insurance = fixtures / "enterprise-holdout-01"
    xlsx = fixtures / "workbook-holdout-03"
    insurance_scope = {
        "inputs": ["data/notices.csv", "data/terms.json", "data/evidence.csv"],
        "policies": ["policy/triage.md"],
        "csv": "deliverables/triage.csv",
        "json": "deliverables/summary.json",
        "prefix_columns": {"queue_priority": "P"},
    }
    code = tuple(case.slug for case in selected(("ledger-rounding", "scheduler-units")))
    result = [Series(
        "code-econome", "Code économe", "code", code, Decimal("0.06"),
        limits=BenchLimits(calls=12, input_bytes=4000, output_tokens=1200, worker_steps=7, worker_timeout=120,
                           worker_context=8192, repair_model=REPAIR_MODEL),
    )]
    mail_limits = BenchLimits(calls=16, input_bytes=8000, output_tokens=4096, worker_steps=7,
                              worker_timeout=65, worker_context=12_288)
    records_limits = BenchLimits(calls=16, input_bytes=12000, output_tokens=4096, worker_steps=4,
                                 worker_timeout=65, worker_context=12_288)
    xlsx_limits = BenchLimits(calls=12, input_bytes=12000, output_tokens=4096, worker_steps=1,
                              worker_timeout=65, worker_context=12_288)
    for slug, title, strategy, cap, directory, case, limits, option, scope in (
        ("mail-auto", "Courriel auto", "auto", "0.04", mail, "maintenance-reschedule-fr", mail_limits,
         "--draft-plan", json.loads((mail / "maintenance-draft-scope.json").read_text(encoding="utf-8"))),
        ("finance-vorace", "Finance vorace", "vorace", "0.06", finance, "settlement-cutoff-reconciliation",
         records_limits, "--records-plan", json.loads((finance / "records-plan.json").read_text(encoding="utf-8"))),
        ("assurance-vorace", "Assurance vorace", "vorace", "0.06", insurance, "claims-intake-priority",
         records_limits, "--records-plan", insurance_scope),
        ("xlsx-vorace", "XLSX vorace", "vorace", "0.08", xlsx, "print-fleet-monthly-close", xlsx_limits,
         "--workbook-program", json.loads((xlsx / "program-scope.json").read_text(encoding="utf-8"))),
    ):
        load_suite(directory, case)
        plan_option = (option, json.dumps(scope, separators=(",", ":"), ensure_ascii=False))
        result.append(Series(slug, title, "enterprise", (case,), Decimal(cap), strategy, directory,
                             comparator_calls=limits.calls, limits=limits, plan_option=plan_option,
                             records_local_first=records_local_first and option == "--records-plan"))
    return tuple(result)


def sealed_series():
    fixtures = PROJECT / "fixtures"
    configurations = (
        ("code-vorace", "Catalogue · code vorace", "code", "code-holdout-04", "museum-catalog-publications",
         BenchLimits(16, 12000, 4096, 8, 150, 12_288, worker_model=REPAIR_MODEL)),
        ("office-vorace", "Remboursements · entreprise vorace", "enterprise", "office-holdout-03",
         "shuttle-refund-reconciliation-fr", BenchLimits(16, 12000, 4096, 6, 65, 12_288)),
    )
    series = []
    for slug, title, profile, directory, case, limits in configurations:
        suite = fixtures / directory
        load_suite(suite, (case,))
        series.append(Series(slug, title, profile, (case,), Decimal("0.08"), "vorace", suite,
                             comparator_calls=limits.calls, limits=limits))
    return tuple(series)


def plan(preset, suite_dir=None, names=None, *, records_local_first=False):
    if records_local_first and preset != "paired":
        raise ValueError("--records-local-first requires --preset paired")
    if preset in {"paired", "sealed"}:
        if suite_dir is not None or names is not None:
            raise ValueError(f"The {preset} preset uses a fixed set of cases")
        return paired_series(records_local_first=records_local_first) if preset == "paired" else sealed_series()
    if preset == "validation":
        if suite_dir is not None:
            raise ValueError("The validation preset uses the built-in corpus")
        allowed = (*VALIDATION_CODE, *VALIDATION_ENTERPRISE)
        requested = tuple(names) if names is not None else allowed
        if not requested or len(set(requested)) != len(requested) or not set(requested) <= set(allowed):
            raise ValueError("Select distinct validation cases from: " + ", ".join(allowed))
        slugs = tuple(case.slug for case in selected(requested))
        return tuple(
            Series(f"{profile}-auto", title, profile, case_names, Decimal("0.35"), "auto",
                   comparator_calls=16)
            for profile, title, pool in (
                ("code", "Validation code", VALIDATION_CODE),
                ("enterprise", "Validation entreprise", VALIDATION_ENTERPRISE),
            )
            if (case_names := tuple(slug for slug in slugs if slug in pool))
        )
    if preset == "auto-holdout":
        if suite_dir is None:
            raise ValueError("--preset auto-holdout requires --suite-dir")
        suite_dir = suite_dir.expanduser().absolute()
        cases = load_suite(suite_dir, names)
        if len(cases) > 8:
            raise ValueError("The auto-holdout campaign accepts at most eight cases")
        series = tuple(
            Series(f"{profile}-auto", title, profile, slugs, Decimal("0.35"), "auto", suite_dir,
                   comparator_calls=16)
            for profile, title, categories in (
                ("code", "Code auto", {"code"}),
                ("enterprise", "Entreprise auto", {"enterprise", "enterprise-xlsx"}),
            )
            if (slugs := tuple(case.slug for case in cases if case.category in categories))
        )
        if not series:
            raise ValueError("The auto-holdout campaign requires a code or enterprise case")
        return series
    if suite_dir is not None:
        raise ValueError("--suite-dir requires --preset auto-holdout")
    if names is not None:
        raise ValueError("--cases requires the auto-holdout or validation preset")
    if preset == "diagnostic":
        hard, enterprise, cap = DIAGNOSTIC_HARD, DIAGNOSTIC_ENTERPRISE, Decimal("0.75")
    elif preset == "screen":
        hard, enterprise, cap = SCREEN_HARD, SCREEN_ENTERPRISE, Decimal("0.75")
    else:
        hard, enterprise, cap = ("hard",), ("enterprise",), Decimal("1.00")
    hard = tuple(case.slug for case in selected(hard))
    enterprise = tuple(case.slug for case in selected(enterprise))
    return (
        Series("hard-econome", "Hard économe", "code", hard, cap),
        Series("hard-vorace", "Hard vorace", "code", hard, cap, strategy="vorace"),
        Series("enterprise-econome", "Enterprise économe", "enterprise", enterprise, cap),
    )


def pinned_pi_path():
    return Path.home() / ".cache" / "migalia-gamma" / f"pi-{PI_VERSION}" / "node_modules" / ".bin" / "pi"


def checked_pi():
    path = pinned_pi_path()
    package = path.parents[1] / "@earendil-works" / "pi-coding-agent"
    launcher = path.resolve(strict=True)
    metadata = json.loads((package / "package.json").read_text(encoding="utf-8"))
    if (not launcher.is_file() or not os.access(launcher, os.X_OK) or not launcher.is_relative_to(package.resolve())
            or metadata.get("name") != "@earendil-works/pi-coding-agent" or metadata.get("version") != PI_VERSION):
        raise ValueError(f"Expected official Pi {PI_VERSION} at {path}")
    return launcher


def command(series, output, launcher):
    wide = series.strategy in {"auto", "vorace"}
    limits = series.limits or BenchLimits(
        calls=16 if wide else 10, input_bytes=8000 if wide else 4000, output_tokens=OUTPUT_TOKENS,
        worker_steps=20 if wide else 12, worker_timeout=300 if wide else 240, worker_context=12_288 if wide else 8192,
        worker_model=REPAIR_MODEL if series.strategy == "vorace" else WORKER_MODEL, repair_model=REPAIR_MODEL,
    )
    if series.worker_model is not None:
        limits = replace(limits, worker_model=series.worker_model, repair_model=series.worker_model)
    args = [sys.executable, "-m", "mygalia", "bench",
            "--provider", "anthropic", "--model", MODEL, "--cases", ",".join(series.cases),
            "--repeat", str(series.repeats), "--profile", series.profile, "--cocoon", "false", "--mutant",
            "--with-pi", "--pi-bin", str(launcher), "--pi-calls", str(series.comparator_calls),
            "--frontier-only-calls", str(series.comparator_calls),
            "--worker-model", limits.worker_model]
    if limits.repair_model is not None:
        args.extend(("--repair-model", limits.repair_model))
    args.extend([
            "--worker-timeout", str(limits.worker_timeout), "--frontier-timeout", "75",
            "--worker-steps", str(limits.worker_steps), "--worker-context", str(limits.worker_context), "--probe-steps", "5",
            "--frontier-calls", str(limits.calls),
            "--frontier-input-bytes", str(limits.input_bytes),
            "--frontier-output-tokens", str(limits.output_tokens),
            "--out", str(output), "--usd-cap", str(series.cap),
            "--budget-ledger", str(LEDGER), "--total-usd-cap", str(GLOBAL_CAP),
            "--price-in", "0.10", "--price-out", "0.50", "--price-cached", "0.01", "--price-cache-write", "0.20",
    ])
    args.extend(("--strategy", series.strategy))  # explicite : le défaut de Mygalia est adaptatif
    if series.suite_dir:
        args.extend(("--suite-dir", str(series.suite_dir)))
    if series.plan_option:
        args.extend(series.plan_option)
    if series.records_local_first:
        args.append("--records-local-first")
    if series.worker == "none":
        args.extend(("--worker", "none"))
    return args


def now():
    return datetime.now(REPORT_TZ).isoformat(timespec="seconds")


def estimate(series):
    groups = sum(len(item.expected_pairs()) for item in series)
    typical = groups * Decimal("0.005")
    ceiling = sum((item.cap for item in series), Decimal(0))
    return groups * len(ARMS), typical, typical * 3, ceiling


def preview(series):
    passes, low, high, ceiling = estimate(series)
    print(f"{passes} passages prévus · projection {low:.3f} à {high:.3f} USD · plafond par lancement {ceiling} USD")
    print(f"Projection à partir de 0,005 USD par cas à trois bras sur stress. Plafond cumulé {GLOBAL_CAP} USD.")
    for item in series:
        path = RESULTS / "campaign-<run>" / f"{item.slug}.jsonl"
        print(f"\n{item.title} · {len(item.cases)} cas · {item.repeats} passage(s) par bras et par cas · plafond {item.cap} USD")
        print(shlex.join(command(item, path, pinned_pi_path())))


def run_series(args, log_file):
    with log_file.open("x", encoding="utf-8", buffering=1) as log:
        with subprocess.Popen(args, cwd=PROJECT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace", bufsize=1) as process:
            try:
                for line in process.stdout:
                    log.write(line)
                    print(line, end="", flush=True)
                return process.wait()
            except BaseException:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                raise


def inspect_result(path, series, returncode):
    observations, summary = [], None
    pairs = series.expected_pairs()
    planned = {(case, attempt, arm) for case, attempt in pairs for arm in ARMS}
    if not path.exists():
        return 0, None, False
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                if summary is not None:
                    return len(observations), None, False
                if row.keys() == {"summary"} and isinstance(row["summary"], dict):
                    summary = row["summary"]
                else:
                    case, repeat, mode = row["case"], row["repeat"], row["mode"]
                    if not isinstance(case, str) or type(repeat) is not int or not isinstance(mode, str):
                        return len(observations), None, False
                    observations.append((case, repeat, mode))
    except (OSError, KeyError, TypeError, AttributeError, ValueError):
        return len(observations), None, False
    complete = (returncode == 0 and summary is not None and summary.get("all_planned_runs_recorded") is True
                and summary.get("expected_per_arm") == len(pairs)
                and len(observations) == len(planned) and set(observations) == planned)
    return len(observations), summary, complete


def percent(value):
    return "—" if value is None else f"{value:+.1%}"


def budget_line(budget):
    if budget is None:
        return "Solde partagé indisponible."
    return (f"Registre partagé au plafond de {budget['cap_usd']} USD. Confirmé {budget['charged_usd']} USD, "
            f"encore réservé {budget['reserved_usd']} USD, disponible {budget['remaining_usd']} USD.")


def render_series(directory, item, result):
    planned = len(item.expected_pairs())
    lines = [f"## {item.title}", "", f"Profil `{item.profile}` · {len(item.cases)} cas · {planned} passages par bras "
             f"· plafond {item.cap} USD.", "",
             "Cas prévus : " + ", ".join(f"`{case}`" for case in item.cases) + ".", ""]
    if result is None:
        return [*lines, "En attente.", ""]
    state = "Complet" if result.complete else "Inachevé"
    lines.extend([f"{state} · {result.started} à {result.ended} · {result.rows}/{planned * len(ARMS)} passages "
                  f"journalisés · code de sortie {result.returncode}.", "", budget_line(result.budget), ""])
    for extension, title in (("jsonl", "Résultats JSONL"), ("log", "Journal d’exécution")):
        filename = f"{item.slug}.{extension}"
        if (directory / filename).is_file():
            lines.extend([f"[{title}]({filename})", ""])
    usage = (result.summary or {}).get("usage")
    if usage is not None:
        uncertain = usage.get("uncertain", 0)
        lines.extend([f"Décompte de la série {usage['usd']} USD pour {usage['calls']} appels Haiku "
                      f"({uncertain} appel(s) au coût incertain).", ""])
    if not result.complete:
        return lines
    summary = result.summary
    lines.extend(["| Bras | Oracle vert | Clôturé | Jetons Haiku | Jetons tous modèles |",
                  "|---|---:|---:|---:|---:|"])
    for mode, name in (("gamma", "Gamma"), ("frontier", "Haiku seul"), ("pi", f"Pi {PI_VERSION}")):
        arm = summary["arms"][mode]
        total = arm["total_tokens"] if arm["total_tokens"] is not None else "incomplet"
        lines.append(f"| {name} | {arm['checks_passed']}/{planned} | {arm['verified_runs']}/{planned} | "
                     f"{arm['frontier_tokens']} | {total} |")
    pi = summary["gamma_vs_pi"]
    all_paired = summary["paired_successes"] == planned
    supervision_target = ("atteinte" if summary["target_met_in_this_sample"] else "manquée") if all_paired else "indéterminée"
    total_target = "indéterminée"
    total_saving = summary["paired_weighted_total_token_saving"]
    if all_paired and total_saving is not None:
        total_target = "atteinte" if total_saving >= .8 else "manquée"
    handoff = summary["local_handoff"]
    lines.extend(["", f"- Gamma a sollicité Haiku après un oracle vert sur {handoff['first_supervision_after_pass']}/{planned} passages "
                  f"et clôturé en un seul appel de revue sur {handoff['accepted_first_review']}/{planned} passages.",
                  f"- Face à Haiku seul ({summary['paired_successes']}/{planned} paires clôturées), "
                  f"économie de supervision {percent(summary['paired_weighted_saving'])}, "
                  f"économie tous modèles {percent(summary['paired_weighted_total_token_saving'])}. "
                  f"Cible de 80 % en jetons Haiku {supervision_target}, tous modèles {total_target}.",
                  f"- Face à Pi ({pi['both']}/{planned} paires clôturées), économie de supervision "
                  f"{percent(pi['supervision_token_saving'])}, économie tous modèles {percent(pi['total_token_saving'])}, "
                  f"écart de durée {percent(pi['elapsed_time_saving'])}. "
                  f"Clôtures exclusives Gamma {pi['gamma_only']}, Pi {pi['pi_only']}.", ""])
    if limited := pi.get("bridge_input_limited"):
        lines.extend([f"Pi a rencontré la limite d’entrée du pont sur {limited}/{planned} cas. "
                      "Ces passages figurent dans les résultats bruts. "
                      "Le calcul des clôtures comparées les écarte.", ""])
    if routing := summary.get("routing"):
        lines.extend([f"Le routeur a choisi économe {routing['econome']} fois et vorace {routing['vorace']} fois. "
                      f"La classification a utilisé {routing['frontier_calls']} appel(s) Haiku et "
                      f"{routing['frontier_tokens']} jetons, inclus dans la ligne Gamma.", ""])
    return lines


def read_paired_rows(directory, item):
    """Keep the valid prefix of a series journal, including unfinished arms."""
    planned = {(case, attempt, mode) for case, attempt in item.expected_pairs() for mode in ARMS}
    rows = {}
    try:
        with (directory / f"{item.slug}.jsonl").open(encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                if "summary" in row and "case" not in row:
                    break
                key = (row["case"], row["repeat"], row["mode"])
                if key not in planned or key in rows or type(row["repeat"]) is not int:
                    break
                if type(row["oracle_pass"]) is not bool or not isinstance(row["status"], str):
                    break
                counters = [row["frontier"][name] for name in ("calls", "tokens", "uncertain")]
                counters.extend(worker_usage(row, name) for name in ("tokens", "uncertain"))
                if any(type(value) is not int or value < 0 for value in counters):
                    break
                rows[key] = row
    except (OSError, KeyError, TypeError, AttributeError, ValueError):
        pass
    return rows


def paired_cell(row):
    if row is None:
        return "Absent"
    if row["oracle_pass"] and row["status"] == "verified":
        outcome = "Clôturé"
    else:
        outcome = "Oracle vert sans clôture" if row["oracle_pass"] else "Oracle rouge"
    if (row.get("native_termination") or {}).get("limit_reason") == "bridge_input_bytes":
        outcome += " (limite d’entrée Pi)"
    frontier = row["frontier"]["tokens"]
    total = frontier + worker_usage(row)
    remote_unknown = row["frontier"]["uncertain"]
    total_unknown = remote_unknown or worker_usage(row, "uncertain")
    return f"{outcome} · {frontier}{'+?' if remote_unknown else ''} / {total}{'+?' if total_unknown else ''}"


def economy_band(saving):
    if saving is None:
        return "indéterminée"
    if saving > .9:
        return "au-delà de 90 %"
    return "entre 80 % et 90 %" if saving >= .8 else "sous 80 %"


def render_paired_audit(series, rows_by_series, aggregate, complete):
    lines = ["## Clôtures et économies par épreuve", "",
             "Pour chaque bras, jetons Haiku / jetons tous modèles. `+?` indique un décompte incomplet. "
             "Les deux dernières colonnes comparent Gamma à Haiku seul sur les clôtures communes avec comptage disponible.", "",
             "| Série · épreuve | Gamma | Haiku seul | Pi | Économie Haiku | Économie tous modèles |",
             "|---|---|---|---|---:|---:|"]
    for item in series:
        rows = rows_by_series.get(item.slug, {})
        for case, attempt in item.expected_pairs():
            runs = [rows.get((case, attempt, mode)) for mode in ARMS]
            comparison = compare([row for row in runs if row is not None], 1, ARMS, planned_pairs={(case, attempt)})
            cells = " | ".join(paired_cell(row) for row in runs)
            remote = percent(comparison["paired_weighted_saving"])
            total = percent(comparison["paired_weighted_total_token_saving"])
            repetition = f" · essai {attempt}/{item.repeats}" if item.repeats > 1 else ""
            lines.append(f"| {item.title} · `{case}`{repetition} | {cells} | {remote} | {total} |")
    planned = aggregate["expected_per_arm"]
    pairs = aggregate["paired_successes"]
    stats = aggregate["arms"]
    counts = []
    for mode, name in zip(ARMS, ("Gamma", "Haiku seul", "Pi"), strict=True):
        arm = stats[mode]
        frontier = str(arm["frontier_tokens"]) + ("+?" if arm["usage_uncertain"] else "")
        total = str(arm["counted_total_tokens"]) + ("+?" if not arm["total_tokens_complete"] else "")
        counts.append(f"{name} {frontier} / {total}")
    lines.extend(["", "Jetons comptés sur tous les passages journalisés, échecs compris. " + " · ".join(counts) + ".", ""])

    complete = complete and aggregate["all_planned_runs_recorded"]
    remote_band = total_band = "indéterminée"
    if complete and pairs == planned:
        remote_band = economy_band(aggregate["paired_weighted_saving"])
        total_band = economy_band(aggregate["paired_weighted_total_token_saving"])
    pi = aggregate["gamma_vs_pi"]
    comparable_pi = complete and pi["comparable_pairs"] == planned
    difference = pi["gamma_only"] - pi["pi_only"]
    gamma_closures = pi["both"] + pi["gamma_only"]
    pi_closures = pi["both"] + pi["pi_only"]
    at_least_pi = comparable_pi and difference >= 0
    pi_verdict = "indéterminée"
    if comparable_pi and (gamma_closures or pi_closures):
        pi_verdict = "supérieure" if difference > 0 else "égale" if difference == 0 else "inférieure"
    lines.extend(["## Critère sur l’ensemble de la campagne", "",
                  f"Gamma et Haiku seul ont fourni {pairs}/{planned} clôtures communes avec décompte Haiku. "
                  "La cible s’évalue avec toutes les paires prévues et des économies pondérées par le volume de référence.", "",
                  f"- Économie de jetons Haiku {remote_band}. Économie tous modèles {total_band}.",
                  f"- Réussite de Gamma face à Pi {pi_verdict} sur les {pi['comparable_pairs']}/{planned} cas comparables "
                  f"(clôtures Gamma {gamma_closures}, Pi {pi_closures}, communes {pi['both']})."])
    remote_goal = at_least_pi and aggregate["target_met_in_this_sample"]
    total_goal = at_least_pi and aggregate["total_token_target_met_in_this_sample"]
    lines.extend([f"- Cible combinée (au moins autant de clôtures que Pi et 80 % d’économie ou plus face à Haiku seul) "
                  f"{'démontrée' if remote_goal else 'non démontrée'} en jetons Haiku et "
                  f"{'démontrée' if total_goal else 'non démontrée'} tous modèles compris dans cet échantillon.", ""])
    return lines


def write_report(directory, preset, series, results, started, initial_budget, *, failure=None):
    passes, low, high, ceiling = estimate(series)
    complete = len(results) == len(series) and all(result.complete for result in results.values())
    incomplete = failure or any(not result.complete for result in results.values())
    state = "terminée" if complete else "inachevée" if incomplete else "en cours"
    lines = [f"# Campagne Haiku · {preset}", "", f"Début {started} · mise à jour {now()} · campagne {state}.", "",
             "Horaires Europe/Paris.", "",
             f"{passes} passages synthétiques prévus, projection de {low:.3f} à {high:.3f} USD et plafond de {ceiling} USD "
             f"pour ce lancement. Modèle Claude Haiku 5.5, Pi {PI_VERSION}.", "", budget_line(initial_budget), "",
             "Les gains pondérés portent sur les paires clôturées par les deux bras. Le total inclut les travailleurs "
             "locaux lorsqu’ils ont tous fourni un compte. Pour Pi, la clôture combine une fin normale et un oracle vert.", ""]
    if failure:
        lines.extend([failure, ""])
    if preset in AUDITED_PRESETS or any(item.worker == "none" for item in series):
        lines.extend(["[Empreintes du code, des périmètres et des manifestes](provenance.json)", ""])
    if no_worker := [item.title for item in series if item.worker == "none"]:
        lines.extend(["Mode Gamma `--worker none` pour " + ", ".join(no_worker)
                      + ". Spider, les outils déterministes et le superviseur Haiku restent actifs.", ""])
    if local_series := [item.title for item in series if item.worker == "local" and item.records_local_first]:
        lines.extend(["Génération locale en premier pour les plans déclarés de "
                      + ", ".join(local_series) + ".", ""])
    if preset in AUDITED_PRESETS and results:
        pairs = {pair for item in series for pair in item.expected_pairs()}
        planned = len(pairs)
        rows_by_series = {item.slug: read_paired_rows(directory, item) for item in series if item.slug in results}
        observations = [row for rows in rows_by_series.values() for row in rows.values()]
        aggregate = compare(observations, planned, ARMS, planned_pairs=pairs)
        if complete and aggregate["all_planned_runs_recorded"]:
            arms, pi = aggregate["arms"], aggregate["gamma_vs_pi"]
            lines.extend(["## Résultat apparié", "", "| Bras | Clôturé | Oracle vert |",
                          "|---|---:|---:|"])
            for mode, name in (("gamma", "Gamma"), ("frontier", "Haiku seul"), ("pi", f"Pi {PI_VERSION}")):
                arm = arms[mode]
                lines.append(f"| {name} | {arm['verified_runs']}/{planned} | {arm['checks_passed']}/{planned} |")
            lines.extend(["", f"Sur les {aggregate['paired_successes']}/{planned} paires clôturées face à Haiku seul, "
                          f"économie de jetons Haiku {percent(aggregate['paired_weighted_saving'])} pondérée, "
                          f"{percent(aggregate['paired_median_saving'])} en médiane. Tous modèles compris, "
                          f"{percent(aggregate['paired_weighted_total_token_saving'])} pondérée et "
                          f"{percent(aggregate['paired_median_total_token_saving'])} en médiane.", "",
                          f"Face à Pi, les {pi['comparable_pairs']}/{planned} passages comparables comprennent "
                          f"{pi['gamma_only']} clôture(s) exclusive(s) Gamma, {pi['pi_only']} Pi et {pi['both']} communes. "
                          f"Sur les clôtures communes, économie Haiku {percent(pi['supervision_token_saving'])} "
                          f"et économie tous modèles {percent(pi['total_token_saving'])}.", ""])
        lines.extend(render_paired_audit(series, rows_by_series, aggregate, complete))
    for item in series:
        lines.extend(render_series(directory, item, results.get(item.slug)))
    path = directory / "campaign.md"
    temporary = path.with_suffix(".tmp")
    temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    temporary.replace(path)


def run(preset, series):
    launcher = checked_pi()
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise ValueError("Run the campaign through the Anthropic skm profile.")
    os.umask(0o077)
    results_root = PROJECT / RESULTS
    results_root.mkdir(mode=0o700, exist_ok=True)
    lock_path = results_root / ".campaign.lock"
    lock = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Another Haiku campaign is already running.") from error
        ledger = SpendLedger(PROJECT / LEDGER, GLOBAL_CAP)
        initial_budget = ledger.report()
        started = now()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        directory = Path(tempfile.mkdtemp(prefix=f"campaign-{preset}-{stamp}-", dir=results_root))
        if preset in AUDITED_PRESETS or any(item.worker == "none" for item in series):
            sources = sorted((PROJECT / "mygalia").glob("*.py"))
            sources.extend(item.suite_dir / "manifest.json" for item in series if item.suite_dir)
            provenance = {
                "files": {(path.relative_to(PROJECT) if path.is_relative_to(PROJECT) else path).as_posix():
                          sha256(path.read_bytes()).hexdigest() for path in sources},
                "scope_sha256": {item.slug: sha256(item.plan_option[1].encode()).hexdigest()
                                 for item in series if item.plan_option},
                "records_local_first": [item.slug for item in series if item.worker == "local" and item.records_local_first],
                "series": {item.slug: {"repeats": item.repeats, "strategy": item.strategy,
                                       "worker_policy": item.worker,
                                       **({"worker_model": item.worker_model} if item.worker_model is not None else {})}
                           for item in series},
                "pi_launcher_sha256": sha256(launcher.read_bytes()).hexdigest(),
            }
            (directory / "provenance.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")
        results = {}
        write_report(directory, preset, series, results, started, initial_budget)
        print(f"Récapitulatif de campagne · {directory / 'campaign.md'}", flush=True)
        for item in series:
            if Decimal(ledger.report()["remaining_usd"]) <= 0:
                failure = "Le plafond Claude partagé est atteint. Les séries restantes n’ont pas démarré."
                write_report(directory, preset, series, results, started, initial_budget, failure=failure)
                raise ValueError(failure)
            output = directory / f"{item.slug}.jsonl"
            log = directory / f"{item.slug}.log"
            series_started = now()
            print(f"\n{item.title} · {len(item.cases)} cas · plafond {item.cap} USD", flush=True)
            failure = None
            try:
                code = run_series(command(item, output, launcher), log)
            except KeyboardInterrupt:
                code = 130
                failure = "Campagne interrompue par l’opérateur."
            except OSError as error:
                code = 2
                failure = f"Impossible d’exécuter la série. {error}"
            rows, summary, complete = inspect_result(output, item, code)
            try:
                budget = ledger.report()
            except (ArithmeticError, KeyError, OSError, TypeError, ValueError):
                budget, complete, code = None, False, 2
                failure = "Le registre partagé est illisible. La campagne s’arrête."
            results[item.slug] = Result(series_started, now(), code, rows, summary, complete, budget)
            write_report(directory, preset, series, results, started, initial_budget, failure=failure)
            if not complete:
                print(f"Série inachevée · {item.title} · {directory / 'campaign.md'}", file=sys.stderr, flush=True)
                return code if code in {1, 2, 130} else 1
    print(f"Campagne terminée · {directory / 'campaign.md'}", flush=True)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preset", choices=("diagnostic", "screen", "full", "auto-holdout", "validation", "paired", "sealed"),
                        required=True)
    parser.add_argument("--suite-dir", type=Path, help="Local suite for the auto-holdout preset")
    parser.add_argument("--cases", help="Comma-separated case IDs for auto-holdout or validation")
    parser.add_argument("--repeat", type=int, choices=range(1, 11), default=1,
                        help="Passages per case and arm within the existing series cap")
    parser.add_argument("--strategy", choices=("auto", "econome", "vorace"),
                        help="Gamma strategy override for the auto-holdout preset")
    parser.add_argument("--worker", choices=("local", "none"), default="local",
                        help="Select whether Gamma uses local model workers; Spider remains active")
    parser.add_argument("--worker-model", help="Use this installed local Ollama model for initial work and repairs")
    parser.add_argument("--records-local-first", action="store_true",
                        help="Use local generation first on Records plans in the paired preset")
    parser.add_argument("--preview", action="store_true", help="Print the plan without unlocking the vault or writing results")
    args = parser.parse_args(argv)
    try:
        if args.strategy and args.preset != "auto-holdout":
            raise ValueError("--strategy requires --preset auto-holdout")
        if args.worker_model is not None and (not args.worker_model or any(char.isspace() for char in args.worker_model)):
            raise ValueError("--worker-model requires a nonempty local Ollama model name without whitespace")
        series = plan(args.preset, args.suite_dir, args.cases.split(",") if args.cases else None,
                      records_local_first=args.records_local_first)
        series = tuple(replace(item, repeats=args.repeat, worker_model=args.worker_model or item.worker_model,
                               worker=args.worker)
                       for item in series)
        if args.strategy and args.strategy != "auto":
            series = tuple(replace(item, slug=f"{item.profile}-{args.strategy}",
                                   title=f"{item.title.removesuffix(' auto')} {args.strategy}",
                                   strategy=args.strategy) for item in series)
        if args.preview:
            preview(series)
            return 0
        return run(args.preset, series)
    except (ArithmeticError, KeyError, OSError, TypeError, ValueError) as error:
        print(f"mygalia campaign: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
