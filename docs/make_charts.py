#!/usr/bin/env python3
"""Draw the README charts as plain SVG from results/campaign/*/cases.jsonl (no dependency)."""

import json
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RES = ROOT / "results" / "campaign"
OUT = ROOT / "docs" / "images"
INK, MUTED, GRID = "#e8edf2", "#8b98a7", "#263040"
BLUE, ORANGE, GREY = "#2ec4b6", "#f0b429", "#5b6878"


def load(series):
    f = RES / series / "cases.jsonl"
    rows = {}
    if f.exists():
        for line in f.read_text().splitlines():
            if line.strip():
                d = json.loads(line)
                c = d["case"]
                rows[(c["run"], c.get("phase"), c["task"], c["cloud_model"], c["arm"])] = d
    return list(rows.values())


def svg(width, height, body):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" '
            f'height="{height}" font-family="Helvetica, Arial, sans-serif"><rect width="100%" height="100%" rx="10" '
            f'fill="#0b0f17"/>{body}</svg>\n')


def bars(path, title, subtitle, items, unit_max, fmt):
    """items: (label, value, colour, note)."""
    w, row, left, top = 760, 44, 250, 70
    h = top + row * len(items) + 30
    span = w - left - 120
    body = [f'<text x="20" y="30" font-size="18" font-weight="bold" fill="{INK}">{title}</text>',
            f'<text x="20" y="52" font-size="13" fill="{MUTED}">{subtitle}</text>']
    for i, (label, value, colour, note) in enumerate(items):
        y = top + i * row
        bw = max(2, span * value / unit_max)
        body += [f'<text x="{left - 10}" y="{y + 22}" font-size="14" text-anchor="end" fill="{INK}">{label}</text>',
                 f'<rect x="{left}" y="{y + 6}" width="{bw:.1f}" height="24" rx="3" fill="{colour}"/>',
                 f'<text x="{left + bw + 8}" y="{y + 23}" font-size="13" fill="{INK}">{fmt(value)}'
                 f'<tspan fill="{MUTED}"> {note}</tspan></text>']
    (OUT / path).write_text(svg(w, h, "".join(body)))


def rate(rows):
    return sum(r["solved"] for r in rows), len(rows)


def tokens(rows):
    return sum(r.get("cloud_tokens") or 0 for r in rows) / max(1, len(rows))


def main():
    # 1. Cocoon: planted personal data reaching the frontier.
    items = []
    for series, label in (("cocoon-auto", "cocoon auto (default)"), ("cocoon-off", "cocoon off")):
        rows = load(series)
        leaked = sum(1 for r in rows if any((r.get("leaks") or {}).values()))
        ok, n = rate(rows)
        items.append((label, leaked / max(1, n) * 100, BLUE if "auto" in series else ORANGE,
                      f"{leaked}/{n} runs leaked · {ok}/{n} solved"))
    bars("cocoon.svg", "Planted e-mail, phone and API key: did they reach the cloud model?",
         "10 local repair tasks, Claude Haiku 5.5 as supervisor, qwen3:8b worker", items, 100,
         lambda v: f"{v:.0f} %")

    # 2. Economy curve: success vs supervisor tokens (Haiku).
    ab = load("cloud-ladder") + load("hard-tasks")
    alone = [r for r in ab if r["case"]["arm"] == "cloud-alone" and "haiku" in r["case"]["cloud_model"]]
    k = load("frugal-curve")
    items = []
    ok, n = rate(alone)
    items.append(("Haiku alone", ok / n * 100, GREY, f"{ok}/{n} · {tokens(alone):,.0f} tokens"))
    for arm, label in (("frugal-5", "frugal, 5 calls"), ("frugal-3", "frugal, 3 calls"),
                       ("frugal-2", "frugal, 2 calls"), ("frugal-1", "frugal, 1 call")):
        rows = [r for r in k if r["case"]["arm"] == arm]
        if rows:
            ok, n = rate(rows)
            items.append((label, ok / n * 100, ORANGE, f"{ok}/{n} · {tokens(rows):,.0f} tokens"))
    bars("frugal-curve.svg", "Squeezing the supervisor: tokens saved, tasks lost",
         "Tasks solved (%) and supervisor tokens per task · Claude Haiku 5.5 · qwen3:8b worker",
         items, 100, lambda v: f"{v:.0f} %")

    # 3. Supervisor tokens per task by mode and model (neutral + hard tasks).
    items = []
    for model, short in (("haiku", "Haiku"), ("sonnet", "Sonnet"), ("opus", "Opus")):
        for arm, label in (("cloud-alone", "alone"), ("frugal", "frugal"), ("adaptive", "adaptive")):
            rows = [r for r in ab if model in r["case"]["cloud_model"] and r["case"]["arm"] == arm]
            if rows:
                ok, n = rate(rows)
                items.append((f"{short} · {label}", tokens(rows), GREY if arm == "cloud-alone" else BLUE,
                              f"{ok}/{n} solved"))
    top = max(v for _, v, _, _ in items)
    bars("supervisor-tokens.svg", "Cloud tokens per task, with and without the local worker",
         "Mean supervisor tokens · 14 tasks × 3 runs per row", items, top * 1.1, lambda v: f"{v:,.0f}")
    # 4. Spider and Tarantula with qwen3:8b (raw runs of series L9).
    runs = [json.loads(line) for line in (ROOT / "spider" / "benchmarks" / "results" / "L9-cells.jsonl")
            .read_text().splitlines() if line.strip()]
    items = []
    for arm, label in (("tarantula", "Tarantula 2.1"), ("r8-noai", "Spider R8, model-free index"),
                       ("r8", "Spider R8"), ("pi", "pi 0.73.1"), ("baseline", "Bare tool loop")):
        rows = [r for r in runs if r["arm"] == arm]
        neutral = [r for r in rows if 9 <= r["task_n"] <= 12]
        ok = sum(r["passed"] for r in rows)
        items.append((label, ok / len(rows) * 100, ORANGE if arm == "tarantula" else BLUE if arm.startswith("r8")
                      else GREY, f"{ok}/{len(rows)} · neutral {sum(r['passed'] for r in neutral)}/{len(neutral)}"))
    bars("results-qwen.svg", "Repair runs solved with qwen3:8b on your own GPU",
         "12 tasks × 5 runs, same session · neutral = 4 tasks written after tuning", items, 100,
         lambda v: f"{v:.0f} %")
    print("charts written to", OUT)


if __name__ == "__main__":
    main()
