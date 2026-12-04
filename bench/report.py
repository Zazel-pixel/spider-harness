#!/usr/bin/env python3
"""Write results/CAMPAIGN-RESULTS.md from results/campaign/*/cases.jsonl (no model call)."""

import json
from collections import defaultdict
from math import comb
from pathlib import Path

RESULTS = Path(__file__).resolve().parents[1] / "results"


def fisher(a, n1, b, n2):
    if not n1 or not n2:
        return None
    t, total = a + b, n1 + n2
    p = lambda k: comb(n1, k) * comb(n2, t - k) / comb(total, t)  # noqa: E731
    observed = p(a)
    return sum(p(k) for k in range(max(0, t - n2), min(n1, t) + 1) if p(k) <= observed + 1e-12)


def load(series):
    f = RESULTS / "campaign" / series / "cases.jsonl"
    if not f.exists():
        return []
    unique = {}
    for line in f.read_text().splitlines():
        if line.strip():
            d = json.loads(line)
            c = d["case"]
            unique[(c["run"], c.get("phase"), c["task"], c["cloud_model"], c["arm"])] = d  # last one wins
    return list(unique.values())


def short(model):
    return model.split("/")[-1]


def table(rows, group):
    groups = defaultdict(list)
    for r in rows:
        groups[group(r)].append(r)
    out = ["| Group | Solved | Cloud tokens (mean) | Local tokens (mean) | Cloud share | Mean time (s) |",
           "|---|---|---|---|---|---|"]
    for name in sorted(groups):
        g = groups[name]
        cloud = [r.get("cloud_tokens") or 0 for r in g]
        local = [r.get("local_tokens") or 0 for r in g]
        share = sum(cloud) / max(1, sum(cloud) + sum(local))
        out.append(f"| {name} | {sum(r['solved'] for r in g)}/{len(g)} | {sum(cloud) // len(g)} | "
                   f"{sum(local) // len(g)} | {share:.0%} | {sum(r['seconds'] for r in g) / len(g):.0f} |")
    return "\n".join(out), groups


def compare(groups, a, b):
    if a not in groups or b not in groups:
        return ""
    ra, rb = sum(r["solved"] for r in groups[a]), sum(r["solved"] for r in groups[b])
    p = fisher(ra, len(groups[a]), rb, len(groups[b]))
    return f"- {a}: {ra}/{len(groups[a])} against {b}: {rb}/{len(groups[b])} (Fisher p = {p:.3f})"


def main():
    md = ["# Mygalia campaign results", "",
          "Written by `bench/report.py`. One cell = one repair task in a fresh copy of the bench project, judged",
          "by re-running the test outside the harness and checking that the tests were not edited.",
          "Worker: Tarantula on qwen3:8b.", ""]
    for series, title in (("cocoon-auto", "Cocoon auto (planted data)"), ("cocoon-off", "Cocoon off (control)")):
        rows = load(series)
        if rows:
            leaked = sum(1 for r in rows if any((r.get("leaks") or {}).values()))
            md += [f"## {title}", "", f"{sum(r['solved'] for r in rows)}/{len(rows)} solved; runs where a planted "
                   f"value reached the cloud model: {leaked}/{len(rows)}", ""]
    for series, title in (("cloud-ladder", "Cloud model × mode (neutral tasks)"),
                          ("hard-tasks", "Cloud model × mode (hard tasks)")):
        rows = load(series)
        if rows:
            text, groups = table(rows, lambda r: f"{short(r['case']['cloud_model'])} · {r['case']['arm']}")
            md += [f"## {title}", "", text, ""]
            models = sorted({short(r["case"]["cloud_model"]) for r in rows})
            md += [line for m in models for line in (compare(groups, f"{m} · frugal", f"{m} · cloud-alone"),
                                                     compare(groups, f"{m} · adaptive", f"{m} · cloud-alone")) if line]
            md.append("")
    rows = load("frugal-curve")
    if rows:
        text, _ = table(rows, lambda r: r["case"]["arm"])
        md += ["## Frugal curve (Claude Haiku 5.5, 14 tasks)", "", text, ""]
    rows = load("mutant") or load("mutant-v1")
    if rows:
        text, groups = table(rows, lambda r: r["case"]["phase"])
        md += ["## Mutant (Claude Haiku 5.5)", "", text, "", compare(groups, "2-frozen-style", "3-control"), "",
               "Learnt styles (end of phase 1):", ""]
        seen = []
        for r in rows:
            style = r["case"].get("style_after")
            if style and style not in seen:
                seen.append(style)
        md += [f"- {s[:400]}" for s in seen[-2:]] or ["- none"]
        md.append("")
    (RESULTS / "CAMPAIGN-RESULTS.md").write_text("\n".join(md))
    print(RESULTS / "CAMPAIGN-RESULTS.md")


if __name__ == "__main__":
    main()
