#!/usr/bin/env python3
"""Does Prey's failure envelope show the line where the bug is? A free, deterministic bench.

One bug at a time is seeded (a "mutant": `==` turned into `!=`, `<` into `<=`, `and` into `or`, a
constant shifted by one...) into a real Python project that has tests. For every mutant that makes
a test fail:

1. the failing test module is run through the harness by a scripted model (no LLM, no network);
2. the text Prey attaches to the failure is read back;
3. it is scored: is the seeded line inside one of the attached code windows? Is the seeded function
   named by `[PREY_TEST_MAP]`? How many tokens does the envelope cost?

The same question is asked of the context given BEFORE any failure, so that the envelope is credited
only with what it adds.

    python3 benchmarks/prey_localization.py --project /path/to/checkout --out benchmarks/results/prey

Nothing is spent. Mutants are split into two halves by a hash of their identity (`tune` / `hold`):
change Prey looking at `tune` only, then read `hold` once.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_CMP_SWAP = {ast.Eq: "!=", ast.NotEq: "==", ast.Lt: "<=", ast.LtE: "<", ast.Gt: ">=", ast.GtE: ">",
             ast.Is: "is not", ast.IsNot: "is", ast.In: "not in", ast.NotIn: "in"}
_CMP_TEXT = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=",
             ast.Is: "is", ast.IsNot: "is not", ast.In: "in", ast.NotIn: "not in"}
_BIN_SWAP = {ast.Add: ("+", "-"), ast.Sub: ("-", "+")}


@dataclass(slots=True)
class Mutant:
    mid: str
    rel: str
    line: int
    func: str
    kind: str
    before: str
    after: str
    split: str = ""
    failing_modules: list[str] = field(default_factory=list)
    failing_tests: int = 0


def _enclosing_functions(tree: ast.AST) -> dict[int, str]:
    """Line number -> name of the innermost function or class that contains it."""
    owner: dict[int, str] = {}

    def visit(node: ast.AST, name: str) -> None:
        for child in ast.iter_child_nodes(node):
            child_name = name
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                child_name = child.name
                for ln in range(child.lineno, (child.end_lineno or child.lineno) + 1):
                    owner[ln] = child.name
            visit(child, child_name)

    visit(tree, "")
    return owner


def candidates(project: Path, package: str) -> list[Mutant]:
    """Every single-token change this bench knows how to make, in source order."""
    out: list[Mutant] = []
    for fp in sorted((project / package).glob("*.py")):
        rel = fp.relative_to(project).as_posix()
        text = fp.read_text(encoding="utf-8")
        lines = text.splitlines()
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        owner = _enclosing_functions(tree)

        def add(node: ast.AST, kind: str, old: str, new: str, search_from: int, search_to: int) -> None:
            ln = getattr(node, "lineno", 0)
            if ln < 1 or ln > len(lines) or getattr(node, "end_lineno", ln) != ln:
                return  # single-line constructs only: the edit stays one obvious token
            line = lines[ln - 1]
            if line.lstrip().startswith(("#", '"', "'")) or "re.compile" in line or 'r"' in line or "r'" in line:
                return
            seg = line[search_from:search_to]
            m = re.search(rf"(?<![=!<>]){re.escape(old)}(?![=])" if old in {"<", ">", "==", "!=", "<=", ">="} else rf"(?<!\w){re.escape(old)}(?!\w)" if old[0].isalpha() else re.escape(old), seg)
            if not m or not owner.get(ln):
                return
            pos = search_from + m.start()
            mutated = line[:pos] + new + line[pos + len(old):]
            mid = hashlib.sha256(f"{rel}:{ln}:{kind}:{pos}".encode()).hexdigest()[:10]
            out.append(Mutant(mid=mid, rel=rel, line=ln, func=owner[ln], kind=kind, before=line, after=mutated))

        for node in ast.walk(tree):
            if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in _CMP_SWAP:
                op = type(node.ops[0])
                add(node, f"cmp:{_CMP_TEXT[op]}", _CMP_TEXT[op], _CMP_SWAP[op], node.left.end_col_offset or 0,
                    node.comparators[0].col_offset)
            elif isinstance(node, ast.BoolOp) and len(node.values) == 2:
                old, new = ("and", "or") if isinstance(node.op, ast.And) else ("or", "and")
                add(node, f"bool:{old}", old, new, node.values[0].end_col_offset or 0, node.values[1].col_offset)
            elif isinstance(node, ast.BinOp) and type(node.op) in _BIN_SWAP and isinstance(node.right, ast.Constant) \
                    and isinstance(node.right.value, int):
                old, new = _BIN_SWAP[type(node.op)]
                add(node, f"arith:{old}", old, new, node.left.end_col_offset or 0, node.right.col_offset)
            elif isinstance(node, ast.Constant) and isinstance(node.value, bool):
                old, new = ("True", "False") if node.value else ("False", "True")
                add(node, f"const:{old}", old, new, node.col_offset, node.end_col_offset or 0)
    return out


def _copy_project(project: Path, dest: Path, package: str) -> None:
    for name in (package, "tests", "benchmarks", "workbench", "pyproject.toml"):
        src = project / name
        if src.is_dir():
            shutil.copytree(src, dest / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "results", "_runs"))
        elif src.is_file():
            shutil.copy2(src, dest / name)


def _apply(root: Path, mutant: Mutant) -> None:
    fp = root / mutant.rel
    lines = fp.read_text(encoding="utf-8").split("\n")
    assert lines[mutant.line - 1] == mutant.before, mutant.mid
    lines[mutant.line - 1] = mutant.after
    fp.write_text("\n".join(lines), encoding="utf-8")


_FAIL_HEAD_RE = re.compile(r"^(?:FAIL|ERROR): (\S+) \(([^)]+)\)", re.MULTILINE)


def kill_check(project: Path, package: str, mutant: Mutant, timeout_s: int) -> Mutant | None:
    """Run the project's tests on the mutant; keep it when a bounded number of tests fail in a named module."""
    with tempfile.TemporaryDirectory(prefix="preyloc-") as tmp:
        root = Path(tmp)
        _copy_project(project, root, package)
        _apply(root, mutant)
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", SPIDER_HOME=str(root / ".home"))
        try:
            proc = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."], cwd=root,
                                  capture_output=True, text=True, timeout=timeout_s, env=env)
        except subprocess.TimeoutExpired:
            return None
        if proc.returncode == 0:
            return None  # the tests do not see this change
        heads = _FAIL_HEAD_RE.findall(proc.stderr)
        modules = sorted({cls.rsplit(".", 2)[0] for _name, cls in heads if cls.startswith("tests.")})
        if not modules or len(heads) > 12:
            return None  # an import-time crash or a change that breaks everything is not a localisation task
        mutant.failing_modules = modules
        mutant.failing_tests = len(heads)
        mutant.split = "tune" if int(mutant.mid[:2], 16) % 2 == 0 else "hold"
        return mutant


# --- Spectrum-based fault localisation (what Prey could compute itself, with no model call) -----------------
# The failing test module is run once more under `sys.settrace`. A line executed by the failing tests and by
# few passing ones is suspicious (Ochiai score). Standard library only; the cost is one slower test run.
_TRACER_SRC = r'''
import json, math, os, sys, threading, unittest
root = os.path.realpath(os.getcwd()) + os.sep
skip = (os.path.join(root, "tests") + os.sep, os.path.join(root, ".spider") + os.sep)
cur = set()
def tracer(frame, event, arg):
    fn = frame.f_code.co_filename
    if not fn.startswith(root) or fn.startswith(skip):
        return None
    def local(frame, event, arg):
        if event == "line":
            cur.add((fn, frame.f_lineno))
        return local
    cur.add((fn, frame.f_lineno))
    return local
per_test = []
class Result(unittest.TextTestResult):
    def startTest(self, test):
        super().startTest(test); cur.clear(); self._bad = False
        threading.settrace(tracer); sys.settrace(tracer)
    def addFailure(self, test, err):
        super().addFailure(test, err); self._bad = True
    def addError(self, test, err):
        super().addError(test, err); self._bad = True
    def stopTest(self, test):
        sys.settrace(None); threading.settrace(None)
        per_test.append((bool(self._bad), frozenset(cur)))
        super().stopTest(test)
# argv[1]: one test module, several separated by commas, or "*" for every test under tests/
if sys.argv[1] == "*":
    suite = unittest.defaultTestLoader.discover("tests", top_level_dir=".")
else:
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromName(n) for n in sys.argv[1].split(","))
unittest.TextTestRunner(stream=open(os.devnull, "w"), resultclass=Result, verbosity=0).run(suite)
fails = [s for bad, s in per_test if bad]
passes = [s for bad, s in per_test if not bad]
scores = {}
for line in set().union(*fails) if fails else ():
    ef = sum(1 for s in fails if line in s)
    ep = sum(1 for s in passes if line in s)
    scores[line] = ef / math.sqrt(len(fails) * (ef + ep))
out = [[os.path.relpath(fn, root), ln, round(sc, 4)] for (fn, ln), sc in scores.items()]
with open(sys.argv[2], "w", encoding="utf-8") as fh:  # not stdout: the tests print there
    json.dump({"failing": len(fails), "passing": len(passes), "lines": out}, fh)
'''


def sbfl_lines(root: Path, module: str, timeout_s: int = 180) -> dict[str, Any]:
    """Suspiciousness of every line the failing tests of `module` executed, as `[rel, line, score]`."""
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", SPIDER_HOME=str(root / ".home"))
    out_file = root / ".preyloc-trace.json"
    try:
        subprocess.run([sys.executable, "-c", _TRACER_SRC, module, str(out_file)], cwd=root, capture_output=True,
                       text=True, timeout=timeout_s, env=env)
        return json.loads(out_file.read_text(encoding="utf-8"))
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return {}


def rank_functions(root: Path, data: dict[str, Any]) -> list[tuple[str, str, float, int, int]]:
    """Group suspicious lines by enclosing function: `(rel, name, score, first_line, last_line)`, best first."""
    by_file: dict[str, list[tuple[int, float]]] = {}
    for rel, ln, score in data.get("lines") or []:
        by_file.setdefault(rel, []).append((int(ln), float(score)))
    funcs: dict[tuple[str, str], list[float | int]] = {}
    for rel, items in by_file.items():
        try:
            tree = ast.parse((root / rel).read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        spans = sorted(
            ((n.lineno, n.end_lineno or n.lineno, n.name) for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))),
            key=lambda t: t[1] - t[0],
        )
        for ln, score in items:
            span = next(((a, b, name) for a, b, name in spans if a <= ln <= b), None)
            if span is None:
                continue
            key = (rel, span[2])
            cur = funcs.setdefault(key, [0.0, span[0], span[1], 0])
            cur[0] = max(float(cur[0]), score)
            cur[3] = int(cur[3]) + 1
    # Best score first; among equals, the function with fewer executed lines (more specific), then stable order.
    ranked = sorted(funcs.items(), key=lambda kv: (-float(kv[1][0]), int(kv[1][3]), kv[0]))
    return [(rel, name, float(v[0]), int(v[1]), int(v[2])) for (rel, name), v in ranked]


def trace_windows(
    root: Path,
    data: dict[str, Any],
    *,
    max_functions: int = 4,
    max_lines_per_function: int = 14,
    context: int = 1,
) -> list[tuple[str, int, int]]:
    """What a trace-guided envelope would show: in each of the best-ranked functions, the most suspicious lines.

    A short function is shown whole. In a long one, only the runs of lines that carry the function's best
    score are shown (with `context` lines around), first runs first, within `max_lines_per_function`.
    """
    line_scores: dict[str, dict[int, float]] = {}
    for rel, ln, score in data.get("lines") or []:
        line_scores.setdefault(rel, {})[int(ln)] = float(score)
    out: list[tuple[str, int, int]] = []
    for rel, _name, score, first, last in rank_functions(root, data)[:max_functions]:
        if last - first + 1 <= max_lines_per_function:
            out.append((rel, first, last))
            continue
        hot = sorted(ln for ln, sc in line_scores.get(rel, {}).items() if first <= ln <= last and sc >= score)
        budget = max_lines_per_function
        run_start = prev = None
        runs: list[tuple[int, int]] = []
        for ln in hot:
            if run_start is None:
                run_start = prev = ln
            elif ln - prev <= 1 + 2 * context:
                prev = ln
            else:
                runs.append((run_start, prev))
                run_start = prev = ln
        if run_start is not None:
            runs.append((run_start, prev))
        for a, b in runs:
            lo, hi = max(first, a - context), min(last, b + context)
            size = hi - lo + 1
            if size > budget:
                hi = lo + budget - 1
                size = budget
            if size <= 0:
                break
            out.append((rel, lo, hi))
            budget -= size
            if budget <= 0:
                break
    return out


SBFL_SCOPE = "module"  # "module": the failing module alone; "failing": every failing module; "suite": all tests


def score_sbfl(project: Path, package: str, mutant: Mutant) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="preyloc-") as tmp:
        root = Path(tmp)
        _copy_project(project, root, package)
        _apply(root, mutant)
        scope = {"module": mutant.failing_modules[0], "failing": ",".join(mutant.failing_modules), "suite": "*"}[SBFL_SCOPE]
        t0 = time.monotonic()
        data = sbfl_lines(root, scope, timeout_s=600)
        trace_seconds = round(time.monotonic() - t0, 1)
        ranked = rank_functions(root, data)
        line_scores = {(rel, int(ln)): float(sc) for rel, ln, sc in data.get("lines") or []}
        trace_windows_cached = {
            "f3": trace_windows(root, data, max_functions=3),
            "f4": trace_windows(root, data, max_functions=4),
            "f6": trace_windows(root, data, max_functions=6),
            "f4w8": trace_windows(root, data, max_functions=4, max_lines_per_function=8),
            "f6w8": trace_windows(root, data, max_functions=6, max_lines_per_function=8),
        }
    mine = line_scores.get((mutant.rel, mutant.line))
    better = sum(1 for sc in line_scores.values() if mine is not None and sc > mine)
    ties = sum(1 for sc in line_scores.values() if mine is not None and sc == mine)
    func_rank = next((i + 1 for i, (rel, name, *_rest) in enumerate(ranked) if rel == mutant.rel and name == mutant.func), 0)
    shown: dict[str, Any] = {}
    for label, kw in (("f3", {"max_functions": 3}), ("f4", {"max_functions": 4}), ("f6", {"max_functions": 6}),
                      ("f4w8", {"max_functions": 4, "max_lines_per_function": 8}),
                      ("f6w8", {"max_functions": 6, "max_lines_per_function": 8})):
        wins = trace_windows_cached.get(label)
        shown[f"line_shown_{label}"] = any(rel == mutant.rel and lo <= mutant.line <= hi for rel, lo, hi in wins)
        shown[f"tokens_{label}"] = sum(hi - lo + 1 for _r, lo, hi in wins) * 12 + 14 * len(wins)
    top = ranked[:3]
    return {
        "mid": mutant.mid, "split": mutant.split, "rel": mutant.rel, "line": mutant.line, "func": mutant.func,
        "kind": mutant.kind, "module": mutant.failing_modules[0],
        "traced": bool(data), "failing": data.get("failing", 0), "passing": data.get("passing", 0),
        "scope": SBFL_SCOPE, "trace_seconds": trace_seconds,
        "lines_scored": len(line_scores),
        "line_executed_by_failing": mine is not None,
        "line_rank_best": (better + 1) if mine is not None else 0,
        "line_rank_worst": (better + ties) if mine is not None else 0,
        "func_rank": func_rank,
        "func_top1": func_rank == 1, "func_top3": 1 <= func_rank <= 3, "func_top5": 1 <= func_rank <= 5,
        "top3_tokens": sum((b - a + 1) for _r, _n, _s, a, b in top) * 12,  # ~12 tokens per numbered line
        **shown,
        "func_score": next((sc for rel, name, sc, _a, _b in ranked if rel == mutant.rel and name == mutant.func), 0.0),
        "funcs_ranked": len(ranked),
        "funcs_with_top_score": sum(1 for _r, _n, sc, _a, _b in ranked if ranked and sc == ranked[0][2]),
        "funcs_scoring_at_least_mine": sum(
            1 for _r, _n, sc, _a, _b in ranked
            if sc >= next((s2 for r2, n2, s2, _x, _y in ranked if r2 == mutant.rel and n2 == mutant.func), 9.0)
        ),
    }


def summarize_sbfl(rows: list[dict[str, Any]], title: str) -> str:
    n = len(rows)
    if not n:
        return f"### {title}\n\n(no mutant)\n"

    def pct(key: str) -> str:
        k = sum(1 for r in rows if r[key])
        return f"{k}/{n} ({100 * k / n:.0f} %)"

    return "\n".join([
        f"### {title} — {n} mutants",
        "",
        "| Tracing the failing tests (no model call) | Mutants |",
        "|---|---:|",
        f"| Seeded line executed by a failing test | {pct('line_executed_by_failing')} |",
        f"| Seeded function ranked 1st | {pct('func_top1')} |",
        f"| Seeded function in the top 3 | {pct('func_top3')} |",
        f"| Seeded function in the top 5 | {pct('func_top5')} |",
        "",
        "| Trace-guided windows (functions kept, lines per function) | Seeded line shown | Median tokens |",
        "|---|---:|---:|",
        *[
            f"| {desc} | {pct('line_shown_' + key)} | {statistics.median(r['tokens_' + key] for r in rows):.0f} |"
            for key, desc in (("f3", "3 functions, 14 lines"), ("f4", "4 functions, 14 lines"), ("f6", "6 functions, 14 lines"),
                              ("f4w8", "4 functions, 8 lines"), ("f6w8", "6 functions, 8 lines"))
            if rows and ("line_shown_" + key) in rows[0]
        ],
        "",
        f"Top-3 functions shown whole: median ~{statistics.median(r['top3_tokens'] for r in rows):.0f} tokens. "
        f"Tracing time: median {statistics.median(r.get('trace_seconds', 0) for r in rows):.1f} s "
        f"(max {max(r.get('trace_seconds', 0) for r in rows):.1f} s).",
        "",
    ])


_WINDOW_RE = re.compile(r"#### `([^`]+)` \(lines (\d+)-(\d+)/\d+")
_PACK_FULL_RE = re.compile(r"#### `([^`]+)` \(COMPLETE FILE")
_PACK_SLICE_RE = re.compile(r"#### `([^`]+)` \([^)]*?L(\d+)-(\d+)")


def score_envelope(project: Path, package: str, mutant: Mutant, prey_enabled: bool = True) -> dict[str, Any]:
    """Run the failing module through the harness with a scripted model and score what the model would see."""
    from spider_harness.agent import SpiderAgent
    from spider_harness.config import SpiderPaths, default_config, ensure_spider_dirs, write_default_config
    from spider_harness.db import SpiderDB
    from spider_harness.indexer import SpiderIndexer
    from spider_harness.llm import LLMResponse, LLMToolCall, MockLLMProvider
    from spider_harness.tokens import estimate_tokens

    module = mutant.failing_modules[0]
    check = f"python3 -m unittest {module}"
    request = f"`{check}` fails. Find the bug in the code (not in the tests), fix it and re-run the check."
    with tempfile.TemporaryDirectory(prefix="preyloc-") as tmp:
        root = Path(tmp)
        _copy_project(project, root, package)
        _apply(root, mutant)
        paths = SpiderPaths.from_root(root)
        ensure_spider_dirs(paths)
        cfg = default_config()
        cfg.budgets.lazy_ai_index = True
        cfg.prey.enabled = prey_enabled
        cfg.scaffold.share_profiles_globally = False
        write_default_config(paths, cfg)
        seen: list[str] = []
        steps = [LLMResponse(tool_calls=[LLMToolCall(id="c1", name="exec", arguments={"command": check})])]

        def handler(messages, _tools, _jm):
            seen.append(str(messages[-1].get("content")))
            return steps[len(seen) - 1] if len(seen) <= len(steps) else LLMResponse(content="Stopping here.")

        with SpiderDB(paths.db_file) as db:
            SpiderIndexer().sync(paths, db, cfg, provider=None, full=False)
            agent = SpiderAgent(paths, db, cfg, MockLLMProvider(handler=handler), auto_sync_before_turn=False)
            agent.run_turn(request, max_steps=3)
        pack = seen[0] if seen else ""
        tool_out = seen[1] if len(seen) > 1 else ""

    env_at = tool_out.find("[PREY_ENVELOPE")
    envelope = tool_out[env_at:] if env_at >= 0 else ""
    raw = tool_out[:env_at] if env_at >= 0 else tool_out
    windows = [(m.group(1), int(m.group(2)), int(m.group(3))) for m in _WINDOW_RE.finditer(envelope)]
    in_window = any(rel == mutant.rel and lo <= mutant.line <= hi for rel, lo, hi in windows)
    file_in_window = any(rel == mutant.rel for rel, _lo, _hi in windows)
    pack_full = mutant.rel in set(_PACK_FULL_RE.findall(pack))
    pack_slice = any(rel == mutant.rel and lo <= mutant.line <= hi
                     for rel, lo, hi in ((m.group(1), int(m.group(2)), int(m.group(3))) for m in _PACK_SLICE_RE.finditer(pack)))
    code_line = mutant.after.strip()
    raw_frames = set(re.findall(r'File "[^"]*?/(' + re.escape(package) + r'/[^"]+)", line (\d+)', raw))
    return {
        "mid": mutant.mid, "split": mutant.split, "rel": mutant.rel, "line": mutant.line, "func": mutant.func,
        "kind": mutant.kind, "module": module, "failing_tests": mutant.failing_tests,
        "line_in_envelope": in_window,
        "file_in_envelope": file_in_window,
        "func_named_by_test_map": bool(re.search(rf"\(`{re.escape(mutant.func)}`\)", envelope)),
        "line_text_in_envelope": bool(code_line) and code_line in envelope,
        "line_in_start_context": pack_full or pack_slice or (bool(code_line) and code_line in pack),
        "file_in_start_context": mutant.rel in pack,
        "line_in_traceback": (mutant.rel, str(mutant.line)) in raw_frames,
        "file_in_traceback": any(rel == mutant.rel for rel, _ln in raw_frames),
        "envelope_tokens": estimate_tokens(envelope) if envelope else 0,
        "raw_output_tokens": estimate_tokens(raw),
        "windows": len(windows),
        "has_envelope": bool(envelope),
    }


def summarize(rows: list[dict[str, Any]], title: str) -> str:
    if not rows:
        return f"### {title}\n\n(no mutant)\n"
    n = len(rows)

    def pct(key: str) -> str:
        k = sum(1 for r in rows if r[key])
        return f"{k}/{n} ({100 * k / n:.0f} %)"

    neither = [r for r in rows if not r["line_in_start_context"]]
    gained = sum(1 for r in neither if r["line_in_envelope"])
    return "\n".join([
        f"### {title} — {n} mutants",
        "",
        "| What the model can see | Mutants |",
        "|---|---:|",
        f"| Seeded line inside an envelope window | {pct('line_in_envelope')} |",
        f"| Seeded file among the envelope windows | {pct('file_in_envelope')} |",
        f"| Seeded function named in the envelope (test map or trace) | {pct('func_named_by_test_map')} |",
        f"| Seeded line already in the start context | {pct('line_in_start_context')} |",
        f"| Seeded line is a frame of the traceback itself | {pct('line_in_traceback')} |",
        f"| Seeded file appears in the traceback | {pct('file_in_traceback')} |",
        f"| Line absent from the start context, then shown by the envelope | {gained}/{len(neither)} |",
        "",
        f"Envelope: median {statistics.median(r['envelope_tokens'] for r in rows):.0f} tokens "
        f"(max {max(r['envelope_tokens'] for r in rows)}), {statistics.median(r['windows'] for r in rows):.0f} windows; "
        f"raw failure output: median {statistics.median(r['raw_output_tokens'] for r in rows):.0f} tokens.",
        "",
    ])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", type=Path, required=True, help="Python checkout with a package and a tests/ folder")
    parser.add_argument("--package", default="spider_harness")
    parser.add_argument("--sample", type=int, default=240, help="candidates drawn (seeded) before the kill check")
    parser.add_argument("--seed", type=int, default=20261201)
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--kill-timeout", type=int, default=120)
    parser.add_argument("--mutants", type=Path, help="reuse a mutants.json written by a previous run (skips the kill check)")
    parser.add_argument("--split", choices=("tune", "hold", "all"), default="all")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--label", default="base")
    parser.add_argument("--sbfl", action="store_true", help="score the tracing-based localisation instead of the envelope")
    parser.add_argument("--sbfl-scope", choices=("module", "failing", "suite"), default="module",
                        help="which tests are traced: the failing module, every failing module, or the whole suite")
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    project = args.project.resolve()

    mutants_file = args.mutants or (args.out / "mutants.json")
    if mutants_file.is_file():
        mutants = [Mutant(**m) for m in json.loads(mutants_file.read_text(encoding="utf-8"))]
    else:
        pool = candidates(project, args.package)
        random.Random(args.seed).shuffle(pool)
        drawn = pool[: args.sample]
        with ThreadPoolExecutor(max_workers=args.jobs) as ex:
            kept = [m for m in ex.map(lambda m: kill_check(project, args.package, m, args.kill_timeout), drawn) if m]
        mutants = sorted(kept, key=lambda m: m.mid)
        mutants_file.write_text(json.dumps([asdict(m) for m in mutants], indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"{len(pool)} candidates, {len(drawn)} drawn, {len(mutants)} seen by the tests -> {mutants_file}")

    chosen = [m for m in mutants if args.split == "all" or m.split == args.split]
    rows: list[dict[str, Any]] = []
    global SBFL_SCOPE
    SBFL_SCOPE = args.sbfl_scope
    scorer = score_sbfl if args.sbfl else score_envelope
    with ThreadPoolExecutor(max_workers=args.jobs) as ex:
        for row in ex.map(lambda m: scorer(project, args.package, m), chosen):
            rows.append(row)
    (args.out / f"{args.label}-{args.split}.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    report = (summarize_sbfl if args.sbfl else summarize)(rows, f"{args.label} · split `{args.split}`")
    (args.out / f"{args.label}-{args.split}.md").write_text(report, encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
