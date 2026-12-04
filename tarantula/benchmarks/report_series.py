#!/usr/bin/env python3
"""Turn the cells written by `run_series.py` into the tables of AUDIT.md (Markdown, in French).

    python3 benchmarks/report_series.py benchmarks/results/r4/C-cells.jsonl
    python3 benchmarks/report_series.py benchmarks/results/r4/L1-cells.jsonl benchmarks/results/r4/L2-cells.jsonl

Cells dropped for an infrastructure failure are not counted. Nothing here calls a model.
"""

from __future__ import annotations

import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any

ARM_ORDER = ["baseline", "pi", "original", "r3", "r4"]
ARM_NAMES = {"baseline": "Baseline", "pi": "`pi`", "original": "Spider original", "r3": "Spider R3", "r4": "Spider R4"}
IN_SAMPLE = {1, 2, 3, 4, 5}
HELD_OUT = {6, 7, 8}


def fr(value: float, digits: int = 0) -> str:
    text = f"{value:,.{digits}f}".replace(",", " ").replace(".", ",")
    return text


def fisher_two_sided(a: int, b: int, c: int, d: int) -> float:
    """Exact two-sided p-value of the 2x2 table [[a, b], [c, d]] (successes/failures of two arms)."""
    row1, row2, col1, total = a + b, c + d, a + c, a + b + c + d
    if total == 0:
        return 1.0

    def prob(x: int) -> float:
        return math.comb(col1, x) * math.comb(total - col1, row1 - x) / math.comb(total, row1)

    observed = prob(a)
    low, high = max(0, row1 - (total - col1)), min(row1, col1)
    return min(1.0, sum(p for x in range(low, high + 1) if (p := prob(x)) <= observed * (1 + 1e-9)))


def load(paths: list[str]) -> list[dict[str, Any]]:
    """Read the cells, keep the last usable record of each (series, arm, task, repeat)."""
    kept: dict[tuple[str, str, int, int], dict[str, Any]] = {}
    dropped = 0
    for path in paths:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            if rec.get("infra_failure"):
                dropped += 1
                continue
            kept[(rec["series"], rec["arm"], rec["task_n"], rec["rep"])] = rec
    cells = list(kept.values())
    for cell in cells:
        led, run = cell.get("ledger") or {}, cell.get("runner") or {}
        if led:
            cell["tokens"] = led["prompt_tokens"] + led["output_tokens"]
            cell["setup_tokens"] = led["setup_prompt_tokens"] + led["setup_output_tokens"]
            cell["calls"] = led["calls"]
        else:
            cell["tokens"] = int(run.get("total_tokens_with_setup") or 0)
            cell["setup_tokens"] = int(run.get("setup_tokens") or 0)
            cell["calls"] = int(run.get("llm_calls") or 0)
    cells.sort(key=lambda c: (c["task_n"], ARM_ORDER.index(c["arm"]), c["rep"]))
    if dropped:
        print(f"> {dropped} enregistrement(s) écarté(s) pour panne d'infrastructure.\n")
    return cells


def passes(cells: list[dict[str, Any]]) -> tuple[int, int]:
    return sum(1 for c in cells if c["passed"]), len(cells)


def main(argv: list[str] | None = None) -> int:
    paths = (argv if argv is not None else sys.argv[1:])
    if not paths:
        print(__doc__)
        return 2
    cells = load(paths)
    arms = [a for a in ARM_ORDER if any(c["arm"] == a for c in cells)]
    tasks = sorted({c["task_n"] for c in cells})
    has_ledger = any(c.get("ledger") for c in cells)

    def of(arm: str, task_set: set[int] | None = None) -> list[dict[str, Any]]:
        return [c for c in cells if c["arm"] == arm and (task_set is None or c["task_n"] in task_set)]

    print("### Réussites et jetons par tâche\n")
    print("Chaque case : réussites / passages · médiane des jetons du passage (prompt et sortie, indexation comprise).\n")
    print("| Tâche | " + " | ".join(ARM_NAMES[a] for a in arms) + " |")
    print("|---|" + "---|" * len(arms))
    for task in tasks:
        row = []
        for arm in arms:
            sub = of(arm, {task})
            if not sub:
                row.append("—")
                continue
            k, n = passes(sub)
            row.append(f"{k}/{n} · {fr(statistics.median(c['tokens'] for c in sub))}")
        note = " (hors échantillon)" if task in HELD_OUT else ""
        print(f"| {task}{note} | " + " | ".join(row) + " |")
    for title, task_set in (("**1 à 5**", IN_SAMPLE), ("**1 à 5 sans la 2**", IN_SAMPLE - {2}), ("**6 à 8**", HELD_OUT), ("**Toutes**", set(tasks))):
        row = []
        for arm in arms:
            sub = of(arm, task_set & set(tasks))
            if not sub:
                row.append("—")
                continue
            k, n = passes(sub)
            row.append(f"**{k}/{n}**")
        print(f"| {title} | " + " | ".join(row) + " |")

    print("\n### Par bras, toutes tâches confondues\n")
    header = ["Bras", "Réussites", "Jetons par passage (médiane)", "dont indexation (médiane)", "Appels (médiane)", "Durée (médiane)"]
    if has_ledger:
        header += ["Prompt lu en cache", "Coût réel", "Coût sans cache", "Coût par réussite"]
    print("| " + " | ".join(header) + " |")
    print("|" + "---|" * len(header))
    for arm in arms:
        sub = of(arm)
        k, n = passes(sub)
        row = [ARM_NAMES[arm], f"{k}/{n}", fr(statistics.median(c["tokens"] for c in sub)),
               fr(statistics.median(c["setup_tokens"] for c in sub)), fr(statistics.median(c["calls"] for c in sub)),
               f"{fr(statistics.median(c['wall'] for c in sub))} s"]
        if has_ledger:
            prompt = sum(c["ledger"]["prompt_tokens"] for c in sub)
            read = sum(c["ledger"]["cache_read"] for c in sub)
            cost = sum(c["ledger"]["cost_usd"] for c in sub)
            no_cache = sum(c["ledger"]["cost_no_cache_usd"] for c in sub)
            row += [f"{fr(100 * read / prompt) if prompt else '0'} %", f"{fr(cost, 3)} $", f"{fr(no_cache, 3)} $",
                    f"{fr(1000 * cost / k, 2)} m$" if k else "—"]
        print("| " + " | ".join(row) + " |")
    if has_ledger:
        total = sum(c["ledger"]["cost_usd"] for c in cells)
        print(f"\nCoût total des passages comptés : {fr(total, 3)} $ (m$ = millième de dollar).")
        errors = sum(c["ledger"].get("upstream_400", 0) for c in cells)
        refusals = sum(c["ledger"].get("refusals", 0) for c in cells)
        print(f"Requêtes refusées par l'API pour leur forme (400) : {errors}. Refus du modèle : {refusals}.")
    crashed: dict[str, int] = {}
    for c in cells:
        if c.get("error"):
            crashed[c["arm"]] = crashed.get(c["arm"], 0) + 1
    if crashed:
        print("Passages terminés sur une erreur du lanceur (comptés comme échecs) : "
              + ", ".join(f"{ARM_NAMES[a]} {n}" for a, n in crashed.items()) + ".")

    if "r3" in arms and "r4" in arms:
        print("\n### R4 contre R3\n")
        print("| Tâches | R3 | R4 | Test exact de Fisher (bilatéral) |")
        print("|---|---|---|---|")
        for title, task_set in (("6 à 8 (hors échantillon)", HELD_OUT), ("1 à 5 (dans l'échantillon)", IN_SAMPLE), ("1 à 5 sans la 2", IN_SAMPLE - {2})):
            k3, n3 = passes(of("r3", task_set))
            k4, n4 = passes(of("r4", task_set))
            if not n3 or not n4:
                continue
            p = fisher_two_sided(k4, n4 - k4, k3, n3 - k3)
            print(f"| {title} | {k3}/{n3} | {k4}/{n4} | p = {fr(p, 3)} |")
        med3 = statistics.median(c["tokens"] for c in of("r3"))
        med4 = statistics.median(c["tokens"] for c in of("r4"))
        print(f"\nJetons par passage, médiane : R3 {fr(med3)}, R4 {fr(med4)}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
