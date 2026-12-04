#!/usr/bin/env python3
"""Read an ablation series (`*-cells.jsonl`) and, when given, the gateway ledger: per-arm and per-task tables.

Nothing is run and nothing is spent: this only reads files.

    python3 benchmarks/ablation_report.py benchmarks/results/api/<stamp>-<label>-cells.jsonl \\
        --ledger benchmarks/results/api/claude-ledger.jsonl
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any


def fisher_exact_two_sided(a_pass: int, a_total: int, b_pass: int, b_total: int) -> float:
    """Two-sided Fisher exact test on a 2x2 table (standard library only)."""
    a_fail, b_fail = a_total - a_pass, b_total - b_pass
    row1, col1, n = a_total, a_pass + b_pass, a_total + b_total
    if n == 0:
        return 1.0

    def prob(x: int) -> float:
        return math.comb(col1, x) * math.comb(n - col1, row1 - x) / math.comb(n, row1)

    lo, hi = max(0, row1 - (n - col1)), min(row1, col1)
    observed = prob(a_pass)
    _ = (a_fail, b_fail)
    return min(1.0, sum(p for p in (prob(x) for x in range(lo, hi + 1)) if p <= observed * (1 + 1e-9)))


def load_cells(paths: list[Path]) -> list[dict[str, Any]]:
    cells: list[dict[str, Any]] = []
    for path in paths:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                cells.append(json.loads(line))
    return cells


def load_costs(ledger: Path | None) -> dict[str, dict[str, float]]:
    """Per run label: dollars, requests, tokens read from cache and written to it."""
    out: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    if ledger is None or not ledger.is_file():
        return out
    for line in ledger.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        acc = out[str(row.get("label") or "")]
        acc["cost_usd"] += float(row.get("cost_usd") or 0.0)
        acc["requests"] += 1
        acc["refused"] += 0 if row.get("status") == "ok" else 1
        for key in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
            acc[key] += float(row.get(key) or 0.0)
    return out


def render(cells: list[dict[str, Any]], costs: dict[str, dict[str, float]], reference: str) -> str:
    arms = list(dict.fromkeys(c["arm"] for c in cells))
    tasks = sorted({c["task"] for c in cells})
    by_arm: dict[str, list[dict[str, Any]]] = {a: [c for c in cells if c["arm"] == a] for a in arms}
    ref = by_arm.get(reference, [])
    ref_pass = sum(1 for c in ref if c["passed"])

    def cost_of(c: dict[str, Any]) -> float:
        return float(costs.get(str(c.get("label") or ""), {}).get("cost_usd", 0.0))

    lines = [
        f"- Passes: {len(cells)} · crashed: {sum(1 for c in cells if c.get('crashed'))} · "
        f"total cost in the ledger for these passes: {sum(cost_of(c) for c in cells):.4f} USD",
        "",
        "| Arm | Passes | Rate | Crashes | Fisher p vs `" + reference + "` | Median USD / pass | USD per passed task | Median model calls | Median tokens | Median wall (s) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in arms:
        ents = by_arm[arm]
        ok = [c for c in ents if not c.get("crashed")]
        passed = sum(1 for c in ents if c["passed"])
        pval = "—" if arm == reference or not ref else f"{fisher_exact_two_sided(ref_pass, len(ref), passed, len(ents)):.4f}"
        arm_cost = sum(cost_of(c) for c in ents)
        lines.append(
            f"| `{arm}` | {passed}/{len(ents)} | {100 * passed / max(1, len(ents)):.0f} % | "
            f"{sum(1 for c in ents if c.get('crashed'))} | {pval} | "
            f"{statistics.median([cost_of(c) for c in ok]) if ok else 0:.5f} | "
            f"{(arm_cost / passed) if passed else float('nan'):.5f} | "
            f"{statistics.median([c.get('llm_calls', 0) for c in ok]) if ok else 0:.0f} | "
            f"{statistics.median([c.get('tokens', 0) for c in ok]) if ok else 0:.0f} | "
            f"{statistics.median([c.get('wall', 0.0) for c in ok]) if ok else 0:.1f} |"
        )
    lines += ["", "| Task | " + " | ".join(f"`{a}`" for a in arms) + " |", "|---|" + "---:|" * len(arms)]
    for task in tasks:
        row = []
        for arm in arms:
            ents = [c for c in by_arm[arm] if c["task"] == task]
            row.append(f"{sum(1 for c in ents if c['passed'])}/{len(ents)}")
        lines.append(f"| `{task}` | " + " | ".join(row) + " |")
    lines += ["", "Per-task Fisher p vs `" + reference + "` (secondary, uncorrected):", ""]
    for task in tasks:
        ref_t = [c for c in ref if c["task"] == task]
        parts = []
        for arm in arms:
            if arm == reference:
                continue
            ents = [c for c in by_arm[arm] if c["task"] == task]
            p = fisher_exact_two_sided(sum(1 for c in ref_t if c["passed"]), len(ref_t), sum(1 for c in ents if c["passed"]), len(ents))
            parts.append(f"`{arm}` {p:.4f}")
        lines.append(f"- `{task}`: " + " · ".join(parts))
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("cells", nargs="+", type=Path, help="one or more `*-cells.jsonl` files of the same series")
    parser.add_argument("--ledger", type=Path, default=None)
    parser.add_argument("--reference", default="tarantula")
    args = parser.parse_args(argv)
    cells = load_cells(args.cells)
    if not cells:
        print("No pass found.", file=sys.stderr)
        return 1
    print(render(cells, load_costs(args.ledger), args.reference))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
