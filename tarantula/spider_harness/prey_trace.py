"""Prey line tracer: find where a failing Python test goes wrong, with no model call.

When a `python -m unittest ...` check fails, the harness can run it once more under `sys.settrace`
and compare what the failing tests executed with what the passing ones executed. A line run by every
failing test and by few passing ones is suspicious (Ochiai score, the classic spectrum-based fault
localisation measure). The functions that hold such lines are what the model should read first.

Measured on 104 seeded single-line bugs in an 11 000-line project (`benchmarks/prey_localization.py`):
the traceback names the faulty line for fewer than one bug in ten, while the faulty function is among
the three best-ranked ones for most bugs once enough passing tests are compared.

Standard library only. The tracer is a standalone script: it runs inside the same sandbox as the
check it repeats, with the same interpreter, and never imports this package.
"""

from __future__ import annotations

import ast
import json
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Runs the same tests as `python -m unittest ARGS` (first), then, while time remains, the other tests
# found next to the failing ones: more passing tests make the ranking sharper.
TRACER_SOURCE = r'''
import json, math, os, sys, threading, time, unittest

out_path, budget_s, widen, args = sys.argv[1], float(sys.argv[2]), sys.argv[3] == "1", sys.argv[4:]
# `python -m unittest` puts the working directory first on the import path; a script gets its own folder instead.
_here = os.path.dirname(os.path.realpath(__file__))
sys.path[:] = [os.getcwd()] + [p for p in sys.path if os.path.realpath(p or os.getcwd()) != _here]
root = os.path.realpath(os.getcwd()) + os.sep
deadline = time.monotonic() + budget_s
SKIP_PARTS = {".spider", ".git", ".venv", "venv", "node_modules", "site-packages", "__pycache__"}


def is_project_source(fn):
    if not fn.startswith(root):
        return False
    parts = fn[len(root):].split(os.sep)
    base = parts[-1]
    if SKIP_PARTS.intersection(parts) or "tests" in parts[:-1] or "test" in parts[:-1]:
        return False
    return not (base.startswith("test_") or base.endswith("_test.py") or base == "conftest.py")


cur = set()
known = {}


def tracer(frame, event, arg):
    fn = frame.f_code.co_filename
    ok = known.get(fn)
    if ok is None:
        ok = known[fn] = is_project_source(os.path.realpath(fn)) if fn and fn[0] != "<" else False
    if not ok:
        return None

    def local(frame, event, arg):
        if event == "line":
            cur.add((fn, frame.f_lineno))
        return local

    cur.add((fn, frame.f_lineno))
    return local


per_test, ran_ids, failing_tests = [], set(), []
state = {"truncated": False}


class Result(unittest.TextTestResult):
    def startTest(self, test):
        if time.monotonic() > deadline:
            state["truncated"] = True
            self.stop()
        super().startTest(test)
        cur.clear()
        self._bad = False
        threading.settrace(tracer)
        sys.settrace(tracer)

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._bad = True

    def addError(self, test, err):
        super().addError(test, err)
        self._bad = True

    def stopTest(self, test):
        sys.settrace(None)
        threading.settrace(None)
        ran_ids.add(test.id())
        per_test.append((bool(self._bad), frozenset(cur)))
        if self._bad:
            failing_tests.append(test)
        super().stopTest(test)


def runner():
    return unittest.TextTestRunner(stream=open(os.devnull, "w"), resultclass=Result, verbosity=0)


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


try:
    unittest.main(module=None, argv=["python -m unittest", *args], testRunner=runner(), exit=False)
except SystemExit:
    pass

# More passing evidence: the other tests that live beside the failing ones, until the time is spent.
extra_dirs = []
for test in failing_tests:
    mod = sys.modules.get(type(test).__module__)
    path = getattr(mod, "__file__", None)
    if path:
        start = os.path.dirname(os.path.realpath(path))
        top = os.getcwd() if "." in type(test).__module__ else start
        if (start, top) not in extra_dirs:
            extra_dirs.append((start, top))
for start, top in (extra_dirs[:2] if widen else []):
    if time.monotonic() > deadline:
        state["truncated"] = True
        break
    try:
        found = unittest.defaultTestLoader.discover(start, top_level_dir=top)
    except Exception:
        continue
    more = unittest.TestSuite(t for t in flatten(found) if t.id() not in ran_ids and "_FailedTest" not in t.id())
    if more.countTestCases():
        runner().run(more)

fails = [s for bad, s in per_test if bad]
passes = [s for bad, s in per_test if not bad]
scores = {}
for line in (set().union(*fails) if fails else ()):
    ef = sum(1 for s in fails if line in s)
    ep = sum(1 for s in passes if line in s)
    scores[line] = ef / math.sqrt(len(fails) * (ef + ep))
lines = [[os.path.relpath(os.path.realpath(fn), root.rstrip(os.sep)), ln, round(sc, 4)] for (fn, ln), sc in scores.items()]
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump({"failing": len(fails), "passing": len(passes), "truncated": state["truncated"], "lines": lines}, fh)
'''

_UNITTEST_CMD_RE = re.compile(r"^\s*(\S*python[\d.]*)\s+((?:-[A-Za-z]\S*\s+)*)-m\s+unittest\b(.*)$", re.DOTALL)
_TRAILING_REDIRECT_RE = re.compile(r"(?:\s+(?:\d*>&\d+|&>>?\s*\S+|\d*>>?\s*[^\s|;&]+))+\s*$")


_CD_PREFIX_RE = re.compile(r"^\s*cd\s+(\S+)\s*&&\s*(.+)$", re.DOTALL)


def unittest_invocation(command: str, root: Path | None = None) -> tuple[str, list[str]] | None:
    """`(interpreter, arguments after -m unittest)` for a plain `python -m unittest ...` command, else None.

    Anything with a shell operator is left alone: the tracer repeats one known program, it does not
    re-interpret a shell line. One exception, because models write it all the time: a leading
    `cd . &&` (or `cd <the workspace> &&`) changes nothing and is dropped.
    """
    cmd = _TRAILING_REDIRECT_RE.sub("", (command or "").strip())
    for _ in range(3):
        m_cd = _CD_PREFIX_RE.match(cmd)
        if not m_cd:
            break
        target = m_cd.group(1).strip("'\"")
        same_place = target in {".", "./"}
        if not same_place and root is not None:
            try:
                same_place = Path(target).is_absolute() and Path(target).resolve() == root.resolve()
            except OSError:
                same_place = False
        if not same_place:
            return None
        cmd = _TRAILING_REDIRECT_RE.sub("", m_cd.group(2).strip())
    if not cmd or any(op in cmd for op in ("&&", "||", "|", ";", "`", "$(", "\n", "<", ">")):
        return None
    m = _UNITTEST_CMD_RE.match(cmd)
    if not m:
        return None
    try:
        args = shlex.split(m.group(3))
    except ValueError:
        return None
    return m.group(1), args


def build_trace_command(
    command: str, script_rel: str, out_rel: str, budget_s: float, widen: bool = True, root: Path | None = None
) -> str | None:
    """Shell command that repeats `command` under the tracer and writes its findings to `out_rel`.

    With `widen`, the tracer also runs, while time remains, the other tests stored beside the failing
    ones: they are not part of what was asked, but passing tests are what tells suspects apart.
    """
    parsed = unittest_invocation(command, root)
    if parsed is None:
        return None
    interpreter, args = parsed
    parts = [interpreter, script_rel, out_rel, f"{max(1.0, float(budget_s)):.0f}", "1" if widen else "0", *args]
    return " ".join(shlex.quote(p) for p in parts)


def load_trace(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) and isinstance(data.get("lines"), list) else {}


@dataclass(slots=True, frozen=True)
class SuspectFunction:
    rel: str
    name: str
    score: float
    first_line: int
    last_line: int
    executed_lines: int


def rank_functions(root: Path, data: dict[str, Any]) -> list[SuspectFunction]:
    """Group suspicious lines by enclosing function, most suspicious first.

    Among equal scores, the function with fewer executed lines comes first (a short helper is a more
    specific suspect than the 700-line loop that called it), then file and name for a stable order.
    """
    by_file: dict[str, list[tuple[int, float]]] = {}
    for item in data.get("lines") or []:
        try:
            rel, ln, score = str(item[0]), int(item[1]), float(item[2])
        except (TypeError, ValueError, IndexError):
            continue
        if not rel or rel.startswith("..") or Path(rel).is_absolute():
            continue  # never read outside the workspace on the word of a file written by a child process
        by_file.setdefault(rel, []).append((ln, score))
    found: dict[tuple[str, str, int], list[float | int]] = {}
    root_res = root.resolve()
    for rel, items in by_file.items():
        fp = (root_res / rel).resolve()
        if root_res not in fp.parents or not fp.is_file():
            continue
        try:
            tree = ast.parse(fp.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError, ValueError):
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
            cur = found.setdefault((rel, span[2], span[0]), [0.0, span[1], 0])
            cur[0] = max(float(cur[0]), score)
            cur[2] = int(cur[2]) + 1
    ranked = sorted(found.items(), key=lambda kv: (-float(kv[1][0]), int(kv[1][2]), kv[0][0], kv[0][1]))
    return [
        SuspectFunction(rel=rel, name=name, score=float(v[0]), first_line=first, last_line=int(v[1]), executed_lines=int(v[2]))
        for (rel, name, first), v in ranked
    ]


def suspicious_windows(
    data: dict[str, Any],
    functions: list[SuspectFunction],
    *,
    max_functions: int = 4,
    max_lines_per_function: int = 14,
    context: int = 1,
) -> list[tuple[str, int, int, int]]:
    """Line ranges worth showing, as `(rel, first, last, focus)`.

    A short function is shown whole. In a long one, only the runs of lines carrying the function's best
    score are shown, with `context` lines around, within `max_lines_per_function`.
    """
    line_scores: dict[str, dict[int, float]] = {}
    for item in data.get("lines") or []:
        try:
            line_scores.setdefault(str(item[0]), {})[int(item[1])] = float(item[2])
        except (TypeError, ValueError, IndexError):
            continue
    out: list[tuple[str, int, int, int]] = []
    for fn in functions[: max(0, max_functions)]:
        if fn.last_line - fn.first_line + 1 <= max_lines_per_function:
            out.append((fn.rel, fn.first_line, fn.last_line, fn.first_line))
            continue
        hot = sorted(ln for ln, sc in line_scores.get(fn.rel, {}).items() if fn.first_line <= ln <= fn.last_line and sc >= fn.score)
        runs: list[tuple[int, int]] = []
        for ln in hot:
            if runs and ln - runs[-1][1] <= 1 + 2 * context:
                runs[-1] = (runs[-1][0], ln)
            else:
                runs.append((ln, ln))
        budget = max_lines_per_function
        for a, b in runs:
            lo, hi = max(fn.first_line, a - context), min(fn.last_line, b + context)
            hi = min(hi, lo + budget - 1)
            if hi < lo:
                break
            out.append((fn.rel, lo, hi, a))
            budget -= hi - lo + 1
            if budget <= 0:
                break
    return out
