#!/usr/bin/env python3
"""Run a series of benchmark cells across several harness versions, in rotating order.

A cell is one (arm, task, repeat). Each cell runs in its own process, inside the folder of the
version it tests, so that several versions of the `spider_harness` package never meet in one
interpreter. Protocol: benchmarks/PROTOCOLE-R4.md.

Arms
    baseline, pi   the bare tool loop and `pi`, driven by this folder's runner
    r4             the harness of this folder
    r3             the harness frozen in `_version_r3/`
    original       the harness frozen in `_origine_02h55/`

Local series (free):
    python3 benchmarks/run_series.py --series L1 --provider ollama --model qwen3:8b \\
        --arms r3,r4 --tasks all --repeat 10 --out-dir benchmarks/results/r4 --work-dir /some/scratch

Claude series (paid, through the capped gateway):
    python3 benchmarks/run_series.py --series C --provider anthropic --model claude-haiku-5-5 \\
        --arms baseline,pi,original,r3,r4 --tasks all --repeat 5 --cap-usd 5 \\
        --ledger benchmarks/results/r4/claude-ledger.jsonl --out-dir benchmarks/results/r4 --work-dir /some/scratch

`--fake` replaces generation by a free shape check (nothing is billed). Results are appended to
`<out-dir>/<series>-cells.jsonl`; a cell already present there is not run again.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from benchmarks.claude_gateway import Gateway, GatewayConfig  # noqa: E402

# "r4" pointed at the working tree while R4 was the current version; it is now the frozen copy.
ARM_SOURCES = {"baseline": ".", "pi": ".", "r4": "_version_r4", "r3": "_version_r3", "original": "_origine_02h55",
               "r5": "_version_r5", "r5-noai": "_version_r5",
               "r6": "_version_r6", "r7": "_version_r7", "r8": "_version_r8", "r8-noai": "_version_r8",
               # The Tarantula variant, package v20 as its own session froze it.
               "tarantula": "_version_tarantula", "tarantula-noai": "_version_tarantula",
               # Ablation of R5 on the working tree (same code as R5 plus two switches).
               "r6-all": ".", "r6-trim": ".", "r6-norule": ".", "r6-both": "."}
ARM_MODES = {"baseline": "baseline", "pi": "pi", "r4": "harness", "r3": "harness", "original": "harness",
             "r5": "harness", "r5-noai": "harness",
             "r6": "harness", "r7": "harness", "r8": "harness", "r8-noai": "harness",
             "tarantula": "harness", "tarantula-noai": "harness",
             "r6-all": "harness", "r6-trim": "harness", "r6-norule": "harness", "r6-both": "harness"}
# Extra environment of an arm: `r5-noai` is R5 with its index built without the model.
ARM_ENV = {
    "r5-noai": {"SPIDER_BENCH_INDEX": "noai"},
    "r8-noai": {"SPIDER_BENCH_INDEX": "noai"},
    "tarantula-noai": {"SPIDER_BENCH_INDEX": "noai"},
    "r6-all": {},                                    # both changes of R5 on: must behave like R5
    "r6-trim": {"SPIDER_BENCH_TRIGGER": "0"},        # history trimmed at every step, as in R4
    "r6-norule": {"SPIDER_BENCH_PERSIST": "0"},      # rule 8 of the system prompt off
    "r6-both": {"SPIDER_BENCH_TRIGGER": "0", "SPIDER_BENCH_PERSIST": "0"},
}
TASK_IDS = {
    1: "task1_multifile_bugfix", 2: "task2_thematic_learning", 3: "task3_mcp_discovery",
    4: "task4_multiturn_compaction", 5: "task5_large_file_bugfix", 6: "task6_two_bugs_one_file",
    7: "task7_cause_in_other_file", 8: "task8_report_only",
    # Written by an author who tuned none of the versions compared (`neutral_tasks.py`).
    9: "task9_boundary_one_file", 10: "task10_cause_in_helper", 11: "task11_two_files_two_bugs",
    12: "task12_wrong_default",
}
# A failure of the plumbing, not of the task: the cell is dropped and run once more at the end.
INFRA_STATUSES = {401, 403, 429, 500, 502, 503, 504, 529}
CELL_TIMEOUT_S = 1800
_print_lock = threading.Lock()


def say(text: str) -> None:
    with _print_lock:
        print(text, flush=True)


def package_fingerprint(tree: Path) -> str:
    """Short hash of the `spider_harness` package of a tree: says exactly which code a cell ran."""
    digest = hashlib.sha256()
    for fp in sorted((tree / "spider_harness").glob("*.py")):
        digest.update(fp.name.encode("utf-8"))
        digest.update(fp.read_bytes())
    return digest.hexdigest()[:16]


def prepare_trees(arms: list[str], work_dir: Path) -> dict[str, Path]:
    """Folder each arm runs in. Frozen versions are copied aside and given the current runner."""
    trees: dict[str, Path] = {}
    for arm in arms:
        source = ARM_SOURCES[arm]
        if source == ".":
            trees[arm] = HERE
            continue
        target = work_dir / f"tree-{source.strip('_')}"
        if not target.exists():
            shutil.copytree(HERE / source, target, ignore=shutil.ignore_patterns("__pycache__", "EMPREINTES.sha256", "LISEZ-MOI.txt"))
        # Same tasks and same plumbing for every version: only the runner file is replaced, never the
        # version's own `run_benchmark.py` or package.
        shutil.copy2(HERE / "benchmarks" / "run_matrix.py", target / "benchmarks" / "run_matrix.py")
        shutil.copy2(HERE / "benchmarks" / "neutral_tasks.py", target / "benchmarks" / "neutral_tasks.py")
        trees[arm] = target
    return trees


def ledger_metrics(ledger: Path, label: str) -> dict[str, Any]:
    """What the gateway recorded for one cell (the only token and dollar figures that are comparable)."""
    out: dict[str, Any] = {"calls": 0, "prompt_tokens": 0, "output_tokens": 0, "cache_read": 0, "cache_write": 0,
                           "cost_usd": 0.0, "cost_no_cache_usd": 0.0, "setup_prompt_tokens": 0, "setup_output_tokens": 0,
                           "setup_calls": 0, "upstream_400": 0, "infra": [], "refused_cap": False, "refusals": 0,
                           "peak_prompt": 0}
    if not ledger.exists():
        return out
    seen_tools = False
    for line in ledger.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("label") != label:
            continue
        status = e.get("status")
        if status == "refused_cap":
            out["refused_cap"] = True
            continue
        if status in {"upstream_error", "refused_size", "shape_error"}:
            code = int(e.get("http_status") or 0)
            if code in INFRA_STATUSES or status == "refused_size":
                out["infra"].append(code)
            else:
                out["upstream_400"] += 1
            continue
        if status not in {"ok", "fake"}:
            continue
        prompt = int(e.get("prompt_tokens") or e.get("input_tokens") or 0)
        output = int(e.get("output_tokens") or 0)
        seen_tools = seen_tools or int(e.get("n_tools") or 0) > 0
        if not seen_tools:  # calls made before the first tool-bearing request: the harness's own indexing
            out["setup_calls"] += 1
            out["setup_prompt_tokens"] += prompt
            out["setup_output_tokens"] += output
        out["calls"] += 1
        out["prompt_tokens"] += prompt
        out["output_tokens"] += output
        out["peak_prompt"] = max(out["peak_prompt"], prompt)
        out["cache_read"] += int(e.get("cache_read_input_tokens") or 0)
        out["cache_write"] += int(e.get("cache_creation_input_tokens") or 0)
        out["cost_usd"] += float(e.get("cost_usd") or 0)
        out["cost_no_cache_usd"] += float(e.get("cost_no_cache_usd") or 0)
        if e.get("stop_reason") == "refusal":
            out["refusals"] += 1
    out["cost_usd"] = round(out["cost_usd"], 6)
    out["cost_no_cache_usd"] = round(out["cost_no_cache_usd"], 6)
    return out


def run_cell(cell: dict[str, Any], args: argparse.Namespace, trees: dict[str, Path], gateway_url: str, token: str) -> dict[str, Any]:
    arm, task_n, rep = cell["arm"], cell["task_n"], cell["rep"]
    label = f"{args.series}-{arm}-t{task_n}-r{rep}" + (f"-x{cell['attempt']}" if cell.get("attempt") else "")
    tree = trees[arm]
    cell_out = args.work_dir / "cells" / label
    if cell_out.exists():
        shutil.rmtree(cell_out)
    cell_out.mkdir(parents=True)
    base_url = f"{gateway_url}/r/{label}" if args.provider == "anthropic" else args.ollama_url
    cmd = [
        sys.executable, "benchmarks/run_matrix.py", "--modes", ARM_MODES[arm], "--tasks", str(task_n), "--repeat", "1",
        "--label", label, "--out-dir", str(cell_out), "--model", args.model, "--max-steps", str(args.max_steps),
        "--provider", args.provider, "--base-url", base_url,
    ]
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"}}
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "SPIDER_HOME": str(args.work_dir / "spider-home"), "SPIDER_GATEWAY_TOKEN": token})
    for name in ("SPIDER_BENCH_INDEX", "SPIDER_BENCH_TRIGGER", "SPIDER_BENCH_PERSIST"):
        env.pop(name, None)
    env.update(ARM_ENV.get(arm, {}))
    record: dict[str, Any] = {
        "series": args.series, "arm": arm, "mode": ARM_MODES[arm], "task": TASK_IDS[task_n], "task_n": task_n,
        "rep": rep, "label": label, "provider": args.provider, "model": args.model, "fake": bool(args.fake),
        "package": package_fingerprint(tree), "started": time.strftime("%Y-%m-%d %H:%M:%S"),
        "passed": False, "infra_failure": False,
    }
    t0 = time.perf_counter()
    try:
        done = subprocess.run(cmd, cwd=str(tree), env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=CELL_TIMEOUT_S, check=False)
        produced = sorted(cell_out.glob("*.json"))
        if done.returncode != 0 or not produced:
            record.update({"infra_failure": True, "error": f"runner exit {done.returncode}: {(done.stderr or done.stdout)[-400:]}"})
        else:
            run = json.loads(produced[-1].read_text(encoding="utf-8"))["runs"][0]
            record["passed"] = bool(run.get("passed"))
            record["runner"] = {k: run.get(k) for k in ("tokens_in", "tokens_out", "setup_tokens", "llm_calls", "peak", "wall",
                                                        "timeouts", "duplicates_blocked", "error", "total_tokens", "total_tokens_with_setup")}
            if run.get("error"):
                record["error"] = run["error"]
    except subprocess.TimeoutExpired:
        record.update({"infra_failure": True, "error": f"cell timeout after {CELL_TIMEOUT_S}s"})
    record["wall"] = round(time.perf_counter() - t0, 1)
    if args.provider == "anthropic":
        led = ledger_metrics(args.ledger, label)
        record["ledger"] = led
        if led["infra"] or led["refused_cap"]:
            record["infra_failure"] = True
            record["error"] = f"infrastructure: statuses {led['infra']}, cap refusal {led['refused_cap']}"
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--series", required=True)
    parser.add_argument("--provider", choices=["ollama", "anthropic"], required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--arms", required=True, help="comma list among baseline,pi,original,r3,r4")
    parser.add_argument("--tasks", default="all", help="`all` or a comma list of task numbers")
    parser.add_argument("--repeat", type=int, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True, help="scratch folder (copies of the frozen versions, run files)")
    parser.add_argument("--parallel", type=int, default=1)
    parser.add_argument("--max-steps", type=int, default=10)
    parser.add_argument("--ollama-url", default="http://localhost:11434")
    parser.add_argument("--ledger", type=Path, help="gateway ledger (anthropic); its total counts against the cap")
    parser.add_argument("--cap-usd", type=float, default=5.0)
    parser.add_argument("--fake", action="store_true", help="free dry run: shapes checked, nothing generated")
    args = parser.parse_args(argv)

    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    unknown = [a for a in arms if a not in ARM_SOURCES]
    if unknown:
        parser.error(f"unknown arm(s): {unknown}")
    task_numbers = sorted(TASK_IDS) if args.tasks == "all" else [int(t) for t in args.tasks.split(",")]
    args.out_dir.mkdir(parents=True, exist_ok=True)
    args.work_dir.mkdir(parents=True, exist_ok=True)
    (args.work_dir / "spider-home").mkdir(exist_ok=True)
    trees = prepare_trees(arms, args.work_dir)
    cells_file = args.out_dir / f"{args.series}-cells.jsonl"
    done_keys: set[tuple[str, int, int]] = set()
    if cells_file.exists():
        for line in cells_file.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            if not rec.get("infra_failure"):
                done_keys.add((rec["arm"], rec["task_n"], rec["rep"]))

    gateway: Gateway | None = None
    gateway_url, token = "", ""
    if args.provider == "anthropic":
        if args.ledger is None:
            parser.error("--ledger is required with --provider anthropic")
        gateway = Gateway(GatewayConfig(cap_usd=args.cap_usd, ledger_path=args.ledger, fake=args.fake))
        gateway_url, token = gateway.start(), gateway.token
        say(f"gateway on {gateway_url} | cap {args.cap_usd:.2f} USD | already in the ledger {gateway.spent_usd:.4f} USD | fake={args.fake}")
    parallel = max(1, args.parallel) if args.provider == "anthropic" else 1

    say(f"series {args.series}: arms={arms} tasks={task_numbers} repeat={args.repeat} parallel={parallel} "
        f"packages={ {a: package_fingerprint(trees[a]) for a in arms} }")
    retry: list[dict[str, Any]] = []
    stopped = False

    def finish(rec: dict[str, Any]) -> None:
        nonlocal stopped
        with _print_lock:
            with cells_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        led = rec.get("ledger") or {}
        run = rec.get("runner") or {}
        tokens = led.get("prompt_tokens", 0) + led.get("output_tokens", 0) if led else run.get("total_tokens_with_setup", 0)
        verdict = "INFRA" if rec["infra_failure"] else ("PASS" if rec["passed"] else "FAIL")
        cost = f" ${led.get('cost_usd', 0):.4f}" if led else ""
        say(f"[{rec['rep']}/{args.repeat}] {rec['task']:28} {rec['arm']:9} {verdict:5} tokens={tokens:7d}{cost} "
            f"wall={rec['wall']:6.1f}s" + (f"  {str(rec.get('error'))[:110]}" if rec.get("error") else ""))
        if led.get("refused_cap"):
            stopped = True

    try:
        for rep in range(1, args.repeat + 1):
            for t_index, task_n in enumerate(task_numbers):
                shift = (rep - 1 + t_index) % len(arms)
                group = [{"arm": arm, "task_n": task_n, "rep": rep} for arm in arms[shift:] + arms[:shift]
                         if (arm, task_n, rep) not in done_keys]
                if stopped or (gateway is not None and gateway.cap_reached):
                    stopped = True
                    break
                with ThreadPoolExecutor(max_workers=parallel) as pool:
                    for rec in pool.map(lambda c: run_cell(c, args, trees, gateway_url, token), group):
                        finish(rec)
                        if rec["infra_failure"] and not (rec.get("ledger") or {}).get("refused_cap"):
                            retry.append({"arm": rec["arm"], "task_n": rec["task_n"], "rep": rec["rep"], "attempt": 2})
            if stopped:
                break
        if retry and not stopped:
            say(f"retrying once {len(retry)} cell(s) dropped for an infrastructure failure")
            for cell in retry:
                finish(run_cell(cell, args, trees, gateway_url, token))
    except KeyboardInterrupt:
        say("interrupted: cells already written are kept")
    finally:
        if gateway is not None:
            say(f"gateway total for this ledger: {gateway.spent_usd:.4f} USD (cap {args.cap_usd:.2f})"
                + (" | STOPPED: cap reached" if gateway.cap_reached else ""))
            gateway.stop()
    return 3 if stopped else 0


if __name__ == "__main__":
    raise SystemExit(main())
