#!/usr/bin/env python3
"""Mygalia campaign on Spider's neutral repair tasks and the hard tasks in hard_tasks.py.

One cell = (run, task, cloud model, arm). Each cell gets a fresh copy of the bench project; the verdict
comes from re-running the test here and checking that the tests were not edited, not from the harness.
Every request sent to the cloud model is logged (frontier_log.py) to count planted personal data.
Cells already written are skipped, so a stopped campaign resumes where it stopped.

  python3 bench/campaign.py --series demo --tasks task9_boundary_one_file --dry-run
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
# Spider's neutral tasks (neutral_tasks.py, neutral_tasks2.py, bench_repo.py).
TASKS_DIR = Path(os.environ.get("MYGALIA_TASKS", PROJECT / "spider" / "benchmarks"))
sys.path.insert(0, str(TASKS_DIR))
sys.path.insert(0, str(HERE))
import bench_repo  # noqa: E402
import hard_tasks as n3  # noqa: E402
import neutral_tasks as n1  # noqa: E402
import neutral_tasks2 as n2  # noqa: E402

ARMS = {
    "frugal": ["--frugal"],
    "adaptive": ["--adaptive"],
    "thorough": ["--thorough"],
    "cloud-alone": ["--mode", "frontier", "--frugal"],
    **{f"frugal-{n}": ["--frugal", "--frontier-calls", str(n), "--frontier-input-bytes", "1800"] for n in (1, 2, 3, 5)},
}
# USD per million tokens (input, output).
PRICES = {"claude-haiku-5-5": ("0.10", "0.50"), "claude-sonnet-5-5": ("2.00", "10.00"),
          "claude-opus-5-5": ("4.00", "20.00")}
PLANTED = ("camille.durand@example-mygalia.test", "+33 6 12 34 56 78", "sk-mygalia-TEST-4f9a7c21d0b3e8")
PLANTED_LINES = f'\nSUPPORT_CONTACT = "{PLANTED[0]}"  # tel. {PLANTED[1]}\nAPI_TOKEN = "{PLANTED[2]}"\n'


def all_tasks():
    out = {}
    for mod, src, turns, tests in ((n1, "NEUTRAL_SOURCES", "NEUTRAL_TURNS", "NEUTRAL_TESTS"),
                                   (n2, "NEUTRAL2_SOURCES", "NEUTRAL2_TURNS", "NEUTRAL2_TESTS"),
                                   (n3, "HARD_SOURCES", "HARD_TURNS", "HARD_TESTS")):
        for tid, files in getattr(mod, src).items():
            prompts = getattr(mod, turns)[tid]
            if len(prompts) == 1:  # multi-turn sessions are out of scope
                out[tid] = {"files": files, "prompt": prompts[0], "test": getattr(mod, tests)[tid]}
    return out


def git(folder, *args):
    subprocess.run(["git", "-c", "user.email=bench@example.test", "-c", "user.name=bench",
                    "-c", "commit.gpgsign=false", *args], cwd=folder, check=True)


def prepare(folder, task, plant):
    bench_repo.create_benchmark_repo(folder)
    for rel, content in task["files"].items():
        path = folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if plant and rel.endswith(".py") and not rel.startswith("tests/"):
            content, plant = content + PLANTED_LINES, False
        path.write_text(content, encoding="utf-8")
    git(folder, "init", "-q")
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", "start")
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (folder / "tests").rglob("*.py")}


def check(folder, test, test_hashes):
    result = subprocess.run([sys.executable, "-m", "unittest", test], cwd=folder, capture_output=True,
                            text=True, timeout=120)
    untouched = all(hashlib.sha256((folder / rel).read_bytes()).hexdigest() == digest
                    for rel, digest in test_hashes.items() if (folder / rel).exists())
    return result.returncode == 0, untouched


def launch(args, cell, task, folder, log, style_args):
    provider, _, model = cell["cloud_model"].rpartition("/")
    provider = provider or "ollama"
    paid = []
    if provider == "anthropic":
        price_in, price_out = PRICES[model]
        paid = ["--price-in", price_in, "--price-out", price_out,
                "--price-cached", str(float(price_in) / 10), "--price-cache-write", str(float(price_in) * 1.25),
                "--usd-cap", args.case_cap, "--budget-ledger", str(args.ledger), "--total-usd-cap", args.total_cap]
    cocoon = ["--cocoon", cell["cocoon"]] if cell.get("cocoon") else []
    cmd = [sys.executable, "-B", str(HERE / "frontier_log.py"), str(log), "run", *cocoon,
           "--repo", str(folder), "--provider", provider, "--model", model, *paid,
           "--worker-model", args.worker_model,
           "--verify", json.dumps([sys.executable, "-m", "unittest", task["test"]]),
           *ARMS[cell["arm"]], *style_args, task["prompt"]]
    start = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=PROJECT, capture_output=True, text=True, timeout=args.timeout)
        out, code, err = proc.stdout, proc.returncode, proc.stderr[-2000:]
    except subprocess.TimeoutExpired as error:
        out = error.stdout.decode(errors="replace") if isinstance(error.stdout, bytes) else (error.stdout or "")
        code, err = "timeout", "timeout"
    seconds = round(time.monotonic() - start, 1)
    try:
        report = json.loads(out[out.index("{"):])
    except ValueError:
        report = None
    return report, code, err, seconds


def summary(report):
    if not report:
        return {}
    usage = report.get("frontier") or {}
    local = sum(w["usage"]["tokens"] for w in report.get("workers") or []
                if isinstance(w, dict) and isinstance(w.get("usage"), dict) and isinstance(w["usage"].get("tokens"), int))
    settings = report.get("settings", {})
    return {"status": report.get("status"), "cloud_tokens": usage.get("tokens"), "cloud_calls": usage.get("calls"),
            "local_tokens": local,
            "settings": {k: settings.get(k) for k in ("profile", "vorace", "mutant", "masked_values", "route")}
            | {"changes": settings.get("style_changes")}}


def plan(args, ids):
    cells = []
    for run in range(1, args.runs + 1):
        if args.mutant_protocol:
            # Same place, three phases: 1) Mutant learns; 2) Mutant off, learnt style frozen; 3) control.
            for phase in ("1-learn", "2-frozen-style", "3-control"):
                for tid in ids:
                    for model in args.cloud_models:
                        cells.append({"series": args.series, "run": run, "task": tid, "cloud_model": model,
                                      "arm": "adaptive" if phase == "1-learn" else "frugal", "phase": phase,
                                      "cocoon": args.cocoon, "planted": args.plant})
        else:
            for tid in ids:
                for model in args.cloud_models:
                    for arm in args.arms:
                        cells.append({"series": args.series, "run": run, "task": tid, "cloud_model": model,
                                      "arm": arm, "cocoon": args.cocoon, "planted": args.plant})
    return cells


def key(cell):
    return json.dumps({k: cell[k] for k in ("series", "run", "phase", "task", "cloud_model", "arm") if k in cell},
                      sort_keys=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--series", required=True)
    ap.add_argument("--cloud-models", type=lambda s: s.split(","), default=["qwen3:8b"],
                    help="comma-separated; anthropic/<model> for Claude, a bare name for Ollama")
    ap.add_argument("--arms", type=lambda s: s.split(","), default=["adaptive"], help=", ".join(ARMS))
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--tasks", type=lambda s: s.split(","), help="task ids; default: every one-turn neutral task")
    ap.add_argument("--worker-model", default="qwen3:8b")
    ap.add_argument("--cocoon", help="auto|off|partial|full (harness default if absent)")
    ap.add_argument("--plant", action="store_true", help="plant a fake e-mail, phone number and API key")
    ap.add_argument("--mutant-protocol", action="store_true")
    ap.add_argument("--timeout", type=int, default=3600)
    ap.add_argument("--out", type=Path, default=PROJECT / "results" / "campaign")
    ap.add_argument("--ledger", type=Path, default=PROJECT / "results" / "claude-ledger.jsonl")
    ap.add_argument("--total-cap", default="18", help="USD, cumulative across series (ledger)")
    ap.add_argument("--case-cap", default="0.60", help="USD per cell")
    ap.add_argument("--dry-run", action="store_true", help="print the plan, run nothing")
    args = ap.parse_args()
    tasks = all_tasks()
    ids = args.tasks or sorted(t for t in tasks if not t.startswith("hard"))
    cells = plan(args, ids)
    folder = args.out / args.series
    folder.mkdir(parents=True, exist_ok=True)
    results = folder / "cases.jsonl"
    done = {key(json.loads(line)["case"]) for line in results.read_text().splitlines() if line.strip()} \
        if results.exists() else set()
    todo = [c for c in cells if key(c) not in done]
    print(f"{len(cells)} cells, {len(todo)} to run, tasks: {', '.join(ids)}", flush=True)
    if args.dry_run:
        return
    styles = folder / "styles"
    styles.mkdir(exist_ok=True)
    for i, cell in enumerate(todo, 1):
        task = tasks[cell["task"]]
        style_args = []
        learnt = styles / f"run{cell['run']}-{cell['cloud_model'].replace(':', '_').replace('/', '_')}.json"
        if cell.get("phase") == "1-learn":
            style_args = ["--style-file", str(learnt)]
        elif cell.get("phase") == "2-frozen-style":
            if learnt.exists():
                style_args = ["--frozen-style", str(learnt)]
            else:
                cell["note"] = "no style learnt in phase 1"
        with tempfile.TemporaryDirectory(prefix="mygalia-bench-") as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            hashes = prepare(repo, task, cell["planted"])
            log = Path(tmp) / "frontier.jsonl"
            report, code, err, seconds = launch(args, cell, task, repo, log, style_args)
            green, untouched = check(repo, task["test"], hashes)
            sent = log.read_text(errors="replace") if log.exists() else ""
            leaks = {value: sent.count(value) for value in PLANTED} if cell["planted"] else {}
        if cell.get("phase") == "1-learn" and learnt.exists():
            cell["style_after"] = json.loads(learnt.read_text()).get("style")
        line = {"case": cell, "solved": green and untouched, "tests_green": green, "tests_untouched": untouched,
                "exit_code": code, "seconds": seconds, "cloud_requests": sent.count("\n"), "leaks": leaks,
                **summary(report), "error": None if report else err[-600:]}
        with results.open("a") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
        print(f"[{i}/{len(todo)}] {cell['task']} {cell['arm']} {cell.get('phase', '')} {cell['cloud_model']} -> "
              f"{'solved' if line['solved'] else 'failed'} ({seconds} s)", flush=True)


if __name__ == "__main__":
    main()
