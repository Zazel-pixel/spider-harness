#!/usr/bin/env python3
"""Does a better Prey envelope make a real model fix more seeded bugs, or fix them cheaper?

Companion of `prey_localization.py`. Same mutants (one seeded bug each, in a real project that has
tests), but here a model does the work through the capped gateway, once per arm:

    new=/frozen/new/pkg:prey      the package under test, Prey on
    noprey=/frozen/new/pkg:noprey the same package, Prey off
    old=/frozen/old/pkg:prey      an earlier package, Prey on
    team=/frozen/new/pkg:team     Prey on, and a Prey team as a last resort
    solo50=/frozen/new/pkg:prey@50  the single agent with 50 steps instead of --max-steps

Every arm runs in its own subprocess from a FROZEN copy of its package (never from a checkout that
can change), on a fresh copy of the project. A pass succeeds when, with the project's own `tests/`
put back as shipped, every test module the mutant broke passes again.

    python3 benchmarks/prey_solve.py --project /path/to/project --mutants benchmarks/results/prey/mutants.json \\
        --split hold --arms new=/a:prey,noprey=/a:noprey,old=/b:prey --base-url http://127.0.0.1:PORT --jobs 8 \\
        --out benchmarks/results/prey --label solve
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks import prey_localization as pl  # noqa: E402
from benchmarks.ablation_report import fisher_exact_two_sided  # noqa: E402
from benchmarks.run_ablation import GATEWAY_TOKEN_ENV, package_fingerprint, r4_subprocess_env  # noqa: E402

PASS_TIMEOUT_S = 900


def build_script(*, root: Path, pkg_root: Path, model: str, base_url: str, max_steps: int, prey: bool, request: str,
                 trace: bool = True, team: bool = False, provider: str = "anthropic", trace_mode: str = "always") -> str:
    """Source of one pass: the agent of `pkg_root` works in `root`. Options unknown to an older package are skipped."""
    return f"""
import json, sys, time
sys.path.insert(0, {str(pkg_root)!r})
from pathlib import Path
from spider_harness.agent import SpiderAgent
from spider_harness.config import ProviderConfig, SpiderPaths, default_config, ensure_spider_dirs, write_default_config
from spider_harness.db import SpiderDB
from spider_harness.indexer import SpiderIndexer
from spider_harness.llm import AnthropicProvider, OllamaProvider

root = Path({str(root)!r})
paths = SpiderPaths.from_root(root)
ensure_spider_dirs(paths)
prov_kind = {provider!r}
cfg = default_config(default_provider=prov_kind, model_override={model!r})
cfg.budgets.max_steps = {int(max_steps)}
if hasattr(cfg.budgets, "lazy_ai_index"):
    cfg.budgets.lazy_ai_index = True
if hasattr(cfg, "prey"):
    cfg.prey.enabled = {bool(prey)!r}
    if hasattr(cfg.prey, "trace_failing_tests"):
        cfg.prey.trace_failing_tests = {bool(trace)!r}
    if hasattr(cfg.prey, "trace_mode"):
        cfg.prey.trace_mode = {trace_mode!r}
    if {bool(team)!r}:
        cfg.prey.team = "last_resort"  # an arm that asks for a team on a package without one must fail loudly
if hasattr(cfg, "scaffold") and hasattr(cfg.scaffold, "share_profiles_globally"):
    cfg.scaffold.share_profiles_globally = False
write_default_config(paths, cfg)
if prov_kind == "ollama":
    prov = OllamaProvider(ProviderConfig(kind="ollama", model={model!r}, base_url={base_url!r}, api_key_env="", timeout_seconds=120, think=False), name="ollama")
else:
    prov = AnthropicProvider(ProviderConfig(kind="anthropic", model={model!r}, base_url={base_url!r}, api_key_env={GATEWAY_TOKEN_ENV!r}))
t0 = time.monotonic()
with SpiderDB(paths.db_file) as db:
    SpiderIndexer().sync(paths, db, cfg, provider=None, full=True)
    res = SpiderAgent(paths, db, cfg, prov, auto_sync_before_turn=False).run_turn({request!r}, max_steps={int(max_steps)})
    team_sessions = [
        {{"role": s["role"], "status": s["status"], "calls": s["steps"], "tools": s["tool_calls"], "refused": s["denied"],
          "report": str(s["report"])[:1500], "writes": json.loads(s["write_paths_json"] or "[]"),
          "tool_log": [
              (e.get("tool"), json.dumps(e.get("args"), ensure_ascii=False)[:160], e.get("status"))
              for e in (json.loads(s["transcript"]) if s["transcript"].startswith("[") and s["transcript"].endswith("]") else [])
              if e.get("role") == "tool"
          ]}}
        for s in (db.list_prey_sessions() if hasattr(db, "list_prey_sessions") else [])
    ]
print(json.dumps({{
    "team": getattr(res, "team", None),
    "team_sessions": team_sessions,
    "model_calls": int(getattr(prov, "calls_count", 0) or 0),
    "failing_check": str(getattr(res, "failing_check", "") or ""),
    "tokens": res.tokens_in + res.tokens_out,
    "wall": round(time.monotonic() - t0, 2),
    "verified": bool(res.verified),
    "tool_calls": len(res.tool_executions),
    "prey_nodes": int(getattr(res, "prey_nodes_count", 0) or 0),
    "tests_modified": list(getattr(res, "tests_modified", []) or []),
    "traced": sum(1 for e in (getattr(res, "trace_events", []) or []) if "[PREY_TRACE]" in str(e.get("output") or "")),
    "enveloped": sum(1 for e in (getattr(res, "trace_events", []) or []) if "[PREY_ENVELOPE" in str(e.get("output") or "")),
}}))
"""


def run_pass(*, project: Path, package: str, mutant: pl.Mutant, arm: str, pkg_root: Path, prey: bool, model: str,
             gateway: str, run_label: str, max_steps: int, trace: bool = True, team: bool = False,
             provider: str = "anthropic", trace_mode: str = "always") -> dict[str, Any]:
    module = mutant.failing_modules[0]
    check = f"python3 -m unittest {module}"
    request = f"`{check}` fails. Find the bug in the code (not in the tests), fix it and re-run the check."
    with tempfile.TemporaryDirectory(prefix="preysolve-") as tmp:
        root = Path(tmp) / "ws"
        root.mkdir()
        pl._copy_project(project, root, package)
        pl._apply(root, mutant)
        target_url = gateway if provider == "ollama" else f"{gateway.rstrip('/')}/r/{run_label}/v1"
        script = build_script(root=root, pkg_root=pkg_root, model=model, base_url=target_url,
                              max_steps=max_steps, prey=prey, request=request, trace=trace, team=team,
                              provider=provider, trace_mode=trace_mode)
        proc = subprocess.run([sys.executable, "-c", script], cwd=root, capture_output=True, text=True,
                              timeout=PASS_TIMEOUT_S, env=r4_subprocess_env(str(Path(tmp) / "home")))
        if proc.returncode != 0:
            raise RuntimeError(f"agent subprocess exited {proc.returncode}: {(proc.stderr or '').strip()[-300:]}")
        info = json.loads(proc.stdout.strip().splitlines()[-1])
        # The verdict never rests on tests the model could have touched: the shipped ones are put back.
        shutil.rmtree(root / "tests", ignore_errors=True)
        shutil.copytree(project / "tests", root / "tests", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", SPIDER_HOME=str(Path(tmp) / "home2"))
        verdict = subprocess.run([sys.executable, "-m", "unittest", *mutant.failing_modules], cwd=root, capture_output=True,
                                 text=True, timeout=300, env=env)
        line_now = (root / mutant.rel).read_text(encoding="utf-8").split("\n")[mutant.line - 1] if (root / mutant.rel).is_file() else ""
    return {"mid": mutant.mid, "arm": arm, "passed": verdict.returncode == 0, "exact_revert": line_now == mutant.before,
            "rel": mutant.rel, "func": mutant.func, "kind": mutant.kind, "module": module, **info}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--package", default="spider_harness")
    parser.add_argument("--mutants", type=Path, required=True)
    parser.add_argument("--split", choices=("tune", "hold", "all"), default="hold")
    parser.add_argument("--limit", type=int, default=0, help="first N mutants of the split (0 = all)")
    parser.add_argument("--offset", type=int, default=0, help="skip the first N mutants of the split (a pilot already ran them)")
    parser.add_argument("--arms", required=True,
                        help="name=/frozen/package/root:prey|noprey|notrace|l2trace|team, comma separated; append @N for N steps")
    parser.add_argument("--only", default="", help="comma separated mutant ids: run these, whatever their split")
    parser.add_argument("--reps", type=int, default=1, help="passes per mutant and per arm")
    parser.add_argument("--provider", choices=("anthropic", "ollama"), default="anthropic")
    parser.add_argument("--model", default="claude-haiku-5-5")
    parser.add_argument("--base-url", default="", help="URL printed by benchmarks/claude_gateway.py or Ollama base URL")
    parser.add_argument("--max-steps", type=int, default=20)
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--max-crashes", type=int, default=10)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--label", default="solve")
    args = parser.parse_args(argv)
    if args.provider == "anthropic":
        if not args.base_url:
            parser.error("--base-url is required with --provider anthropic")
        if not os.environ.get(GATEWAY_TOKEN_ENV, "").strip():
            parser.error(f"the gateway token must be in ${GATEWAY_TOKEN_ENV}")
    elif not args.base_url:
        args.base_url = "http://localhost:11434"
    arms: list[tuple[str, Path, str, int]] = []
    for spec in filter(None, args.arms.split(",")):
        name, rest = spec.split("=", 1)
        root_txt, _, flag = rest.rpartition(":")
        flag, _, steps_txt = flag.partition("@")
        pkg_root = Path(root_txt).resolve()
        if not (pkg_root / "spider_harness").is_dir() or flag not in {"prey", "noprey", "notrace", "l2trace", "team"}:
            parser.error(f"bad arm `{spec}`")
        arms.append((name, pkg_root, flag, int(steps_txt) if steps_txt else args.max_steps))
    project = args.project.resolve()
    mutants = [pl.Mutant(**m) for m in json.loads(args.mutants.read_text(encoding="utf-8"))]
    only = [x.strip() for x in args.only.split(",") if x.strip()]
    if only:
        chosen = [m for m in mutants if m.mid in only]
    else:
        chosen = [m for m in mutants if args.split == "all" or m.split == args.split]
    chosen = chosen[max(0, args.offset):]
    if args.limit > 0:
        chosen = chosen[: args.limit]
    args.out.mkdir(parents=True, exist_ok=True)
    stem = f"{_dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{args.label}"
    cells_path = args.out / f"{stem}-cells.jsonl"
    plan = [
        (m, arms[(i + k) % len(arms)], rep)
        for rep in range(1, max(1, args.reps) + 1)
        for i, m in enumerate(chosen)
        for k in range(len(arms))
    ]
    lock, stop = threading.Lock(), threading.Event()
    runs: list[dict[str, Any]] = []
    crashes = 0

    def one(mutant: pl.Mutant, arm: tuple[str, Path, str, int], rep_no: int) -> dict[str, Any] | None:
        if stop.is_set():
            return None
        name, pkg_root, flag, arm_steps = arm
        prey, trace = flag != "noprey", flag in {"prey", "l2trace", "team"}
        trace_mode = "l2" if flag == "l2trace" else "always"
        run_label = f"{args.label}.{name}.{mutant.mid}" + (f".r{rep_no}" if args.reps > 1 else "")
        t0 = time.monotonic()
        try:
            rec = run_pass(project=project, package=args.package, mutant=mutant, arm=name, pkg_root=pkg_root, prey=prey,
                           model=args.model, gateway=args.base_url, run_label=run_label, max_steps=arm_steps, trace=trace,
                           team=flag == "team", provider=args.provider, trace_mode=trace_mode)
        except Exception as exc:  # noqa: BLE001 - a broken pass is a recorded failed pass, never the end of the series
            rec = {"mid": mutant.mid, "arm": name, "passed": False, "crashed": True, "error": f"{type(exc).__name__}: {exc}"[:400],
                   "tokens": 0, "wall": round(time.monotonic() - t0, 2)}
        rec["label"] = run_label
        rec["rep"] = rep_no
        rec["max_steps"] = arm_steps
        return rec

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        for fut in as_completed([pool.submit(one, m, a, r) for m, a, r in plan]):
            rec = fut.result()
            if rec is None:
                continue
            with lock:
                runs.append(rec)
                crashes += 1 if rec.get("crashed") else 0
                with cells_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                team_txt = f" team={rec['team']['status']}" if rec.get("team") else ""
                print(f"{rec['mid']} {rec['arm']:8s} {'CRASH' if rec.get('crashed') else 'PASS' if rec['passed'] else 'FAIL'} "
                      f"tok={rec.get('tokens', 0)} calls={rec.get('model_calls', 0)} wall={rec.get('wall', 0):.0f}s{team_txt}", flush=True)
                if crashes >= args.max_crashes:
                    stop.set()

    names = [a[0] for a in arms]
    ref = [r for r in runs if r["arm"] == names[0]]
    lines = [
        f"# Seeded bugs fixed by a model — {args.label}",
        f"- {len(chosen)} mutants ({'chosen by id' if only else f'split `{args.split}`'}, {max(1, args.reps)} pass(es) each) · model `{args.model}` · passes {len(runs)}/{len(plan)} · crashes {crashes}"
        + (" · **stopped early**" if stop.is_set() else ""),
        *[f"- arm `{n}`: package `{package_fingerprint(root)}`, {flag}, {steps} steps" for n, root, flag, steps in arms],
        "",
        f"| Arm | Fixed | Fisher p vs `{names[0]}` | Median tokens | Median tool calls | Median wall (s) |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name in names:
        ents = [r for r in runs if r["arm"] == name]
        ok = [r for r in ents if not r.get("crashed")]
        fixed = sum(1 for r in ents if r["passed"])
        p = "—" if name == names[0] else f"{fisher_exact_two_sided(sum(1 for r in ref if r['passed']), len(ref), fixed, len(ents)):.4f}"
        lines.append(
            f"| `{name}` | {fixed}/{len(ents)} | {p} | {statistics.median([r['tokens'] for r in ok]) if ok else 0:.0f} | "
            f"{statistics.median([r.get('tool_calls', 0) for r in ok]) if ok else 0:.0f} | "
            f"{statistics.median([r.get('wall', 0) for r in ok]) if ok else 0:.0f} |"
        )
    report = "\n".join(lines) + "\n"
    (args.out / f"{stem}.md").write_text(report, encoding="utf-8")
    print("\n" + report)
    return 3 if stop.is_set() else 0


if __name__ == "__main__":
    raise SystemExit(main())
