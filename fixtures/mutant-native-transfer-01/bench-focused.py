#!/usr/bin/env python3
"""Compare one native Tarantula call with one structured edit on the same evidence."""

import argparse
import ast
from contextlib import nullcontext
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from shutil import copytree
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
spec = spec_from_file_location("mutant_native_transfer_fixture", HERE / "run.py")
base = module_from_spec(spec)
spec.loader.exec_module(base)

from mygalia.records import _json
from mygalia.worker_entry import exact_edit_batch


ARMS = ("native", "structured")
TIMEOUT = 45
DOSSIER_BYTES = 2400
PLAN_REFUSALS = {
    "Invalid focused repair response": "response_shape",
    "Expected up to four exact edits": "edit_count",
    "Invalid focused edit": "edit_shape",
    "Focused repair requires an existing workspace source file": "path_unavailable",
    "Invalid exact replacement": "replacement_shape",
    "Focused repair requires one exact match per target": "missing_or_ambiguous_anchor",
    "Focused repair requires an actual change": "no_change",
    "Focused repair would introduce a syntax error": "syntax",
}


class RoutedWorker:
    def __init__(self, workers, arm):
        self.workers = workers
        self.sandbox = workers.sandbox
        self.arm = arm

    def run(self, worker, root, task, *, verify, stop_on_pass):
        if self.arm == "structured":
            return self.workers.run_focused_repair(root, task, verify=verify)
        return self.workers.run(worker, root, task, verify=verify, stop_on_pass=stop_on_pass)


def build_dossier(case_path, seed, allowed, initial):
    task = (case_path / "task.txt").read_text(encoding="utf-8").strip()
    files = {path: (seed / path).read_bytes() for path in sorted(allowed)}
    packet = {
        "task": task,
        "contract": (seed / "contract.md").read_text(encoding="utf-8"),
        "public_check": base.public_diagnostic(initial),
        "source": {path: {"sha256": base.digest(raw), "lines": [1, len(raw.splitlines())],
                           "code": raw.decode("utf-8")} for path, raw in files.items()},
    }
    dossier = base.encoded(packet)
    if not packet["public_check"].startswith("AssertionError: ") or len(dossier) > DOSSIER_BYTES:
        raise ValueError("The complete public dossier must fit and reproduce a named failure")
    return dossier.decode("utf-8"), files


def syntax(path, content):
    try:
        ast.parse(content, filename=path.name)
    except SyntaxError:
        return "Invalid Python source"
    return None


def native_shape(payload, response):
    tools = {item["function"]["name"] for item in payload.get("tools", [])}
    message = response.get("message")
    calls = message.get("tool_calls", []) if isinstance(message, dict) else None
    metrics = {"structured_calls": 0, "invalid_shapes": 0, "unknown_tools": 0}
    if not isinstance(calls, list):
        metrics["invalid_shapes"] = 1
        return metrics
    metrics["structured_calls"] = len(calls)
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict) or not isinstance(function.get("name"), str):
            metrics["invalid_shapes"] += 1
            continue
        if function["name"] not in tools:
            metrics["unknown_tools"] += 1
        arguments = function.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = _json(arguments)
            except ValueError:
                arguments = None
        if not isinstance(arguments, dict):
            metrics["invalid_shapes"] += 1
    return metrics


class WireObserver:
    def __init__(self, dossier, files, root, arm, *, live, invalid=False):
        self.dossier, self.files, self.root, self.arm = dossier, files, root, arm
        self.live, self.invalid = live, invalid
        self.started = False
        self.wire_error = False
        self.result = {}
        self.planned = {}
        self.original = base.fingerprint(root)
        self.transport = base.actual_ollama

    def mock_response(self):
        if self.arm == "native":
            arguments = [] if self.invalid else {"action": "read", "path": next(iter(self.files))}
            call = {"function": {"name": "fs", "arguments": arguments}}
            return {"message": {"content": "", "tool_calls": [call]}, "prompt_eval_count": 0, "eval_count": 0}
        edits = []
        if self.invalid:
            edits.append({"path": "contract.md", "target": "#", "replacement": "##"})
        else:
            for path, raw in self.files.items():
                source = raw.decode("utf-8")
                edits.append({"path": path, "target": source, "replacement": source + "\n# Offline preflight.\n"})
        return {"message": {"content": json.dumps({"edits": edits})}, "prompt_eval_count": 0, "eval_count": 0}

    def send(self, url, payload, *, timeout):
        messages = [item.get("content") for item in payload.get("messages", [])]
        occurrences = sum(text.count(self.dossier) for text in messages if isinstance(text, str))
        route_ok = (bool(payload.get("tools")) if self.arm == "native" else
                    isinstance(payload.get("format"), dict) and not payload.get("tools"))
        if self.started or occurrences != 1 or not route_ok or not 0 < timeout <= TIMEOUT:
            self.wire_error = True
            raise base.ModelError("Focus pilot exceeded its request contract")
        self.started = True
        response = self.transport(url, payload, timeout=timeout) if self.live else self.mock_response()
        if self.arm == "native":
            self.result = native_shape(payload, response)
            return response
        return self.inspect_plan(response)

    def inspect_plan(self, response):
        message = response.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        reason = "response_shape"
        if response.get("done_reason") == "length":
            reason = "output_limit"
        elif isinstance(content, str):
            try:
                _json(content)  # Keep the existing editor from accepting duplicate JSON fields.
                if base.fingerprint(self.root) != self.original:
                    reason = "stale_revision"
                    raise ValueError("Stale revision")
                batches = exact_edit_batch(content, self.root, protected=lambda path: path not in self.files,
                                           read=lambda path: self.files[path.name].decode("utf-8"),
                                           syntax=syntax)
            except OSError:
                reason = "path_unavailable"
            except ValueError as error:
                reason = PLAN_REFUSALS.get(str(error), reason)
            else:
                for path, edits in batches.items():
                    planned = self.files[path.name].decode("utf-8")
                    for edit in edits:
                        planned = planned.replace(edit["target"], edit["replacement"], 1)
                    self.planned[path.name] = (base.digest(planned.encode()), self.original[path.name][1])
                reason = "accepted" if self.planned else "empty"
        self.result = {"plan": reason, "planned_files": len(self.planned)}
        if reason == "accepted":
            return response
        return {**response, "message": {"content": '{"edits":[]}'}}

    def complete_plan(self):
        return base.fingerprint(self.root) == {**self.original, **self.planned}


class CompletePlanJudge:
    def __init__(self, judge, observer):
        self.judge, self.observer = judge, observer

    def run(self, sandbox, root):
        if not self.observer.complete_plan():
            return base.CommandResult(2, "Incomplete structured edit batch")
        return self.judge.run(sandbox, root)


def trial(workers, root, arm, allowed, working, sealed, initial, dossier, files, *, live, expected=None, invalid=False):
    observer = WireObserver(dossier, files, root, arm, live=live, invalid=invalid)
    judge = CompletePlanJudge(sealed, observer) if arm == "structured" else sealed
    with patch.object(base, "actual_ollama", observer.send):
        row, first_wire = base.trial(RoutedWorker(workers, arm), root, allowed, working, judge, initial,
                                     dossier, "", expected=expected, live=True)
    if observer.wire_error or row["wire"]["requests"] != 1:
        raise ValueError("The benchmark did not exercise exactly one metered request on the common dossier")
    row.update(arm=arm, response=observer.result)
    if arm == "structured":
        row["batch_complete"] = observer.result.get("plan") == "accepted" and observer.complete_plan()
    return row, first_wire


def study(sandbox, output, repeats, live):
    workers = base.local.Workers(sandbox, base.local.UPSTREAM / "spider-harness",
                                 base.local.UPSTREAM / "spider-harness-tarantula-v2",
                                 model=base.MODEL, steps=1, timeout=TIMEOUT, context=base.CONTEXT)
    workers.check("tarantula")
    completed = []
    for repeat in range(1, repeats + 1):
        for index, (case, allowed) in enumerate(base.FIXTURES.items()):
            case_path = HERE / "cases" / case
            working, sealed = (base.verifier(case_path, script) for script in ("work.py", "judge.py"))
            order = ARMS if (repeat + index) % 2 else ARMS[::-1]
            with TemporaryDirectory(prefix="gamma-mutant-focused-") as directory:
                root = Path(directory)
                seed = case_path / "workspace"
                starting = base.fingerprint(seed)
                initial = working.run(sandbox, seed)
                if base.verdict(initial) != "red" or base.verdict(sealed.run(sandbox, seed)) != "red":
                    raise ValueError("The untouched starter must fail both checks")
                dossier, files = build_dossier(case_path, seed, allowed, initial)
                pair = {}
                for arm in order:
                    preview = copytree(seed, root / f"preview-{arm}")
                    row, wire = trial(workers, preview, arm, allowed, working, sealed, initial, dossier, files, live=False)
                    if arm == "structured" and (row["response"].get("plan") != "accepted"
                                                 or not row["batch_complete"] or row["changed_files"] != len(files)):
                        raise ValueError("The preflight structured response did not apply exactly its complete batch")
                    if arm == "native" and (row["response"].get("invalid_shapes")
                                             or row["tools"].get("native_tool_launches") != 1):
                        raise ValueError("The preflight native response did not execute its read")
                    if live:
                        candidate = copytree(seed, root / arm)
                        row, _ = trial(workers, candidate, arm, allowed, working, sealed, initial, dossier, files,
                                       live=True, expected=wire)
                    if row["start_sha256"] != base.digest(base.encoded(starting)):
                        raise ValueError("The paired working copies did not share the same starting state")
                    row.update(case=case, repeat=repeat, dossier_sha256=base.digest(dossier.encode()),
                               dossier_bytes=len(dossier.encode()))
                    base.emit(output, row)
                    pair[arm] = row
                if not live:
                    preview_bad = copytree(seed, root / "preview-invalid")
                    bad, _ = trial(workers, preview_bad, "structured", allowed, working, sealed, initial, dossier, files,
                                   live=False, invalid=True)
                    if bad["response"].get("plan") != "path_unavailable" or bad["changed_files"]:
                        raise ValueError("The forbidden-path preflight changed the workspace")
                    bad_native = copytree(seed, root / "preview-invalid-native")
                    bad, _ = trial(workers, bad_native, "native", allowed, working, sealed, initial, dossier, files,
                                   live=False, invalid=True)
                    if bad["response"].get("invalid_shapes") != 1 or bad["changed_files"]:
                        raise ValueError("The invalid native call preflight was not counted")
                if base.fingerprint(seed) != starting:
                    raise ValueError("The synthetic starter changed during the experiment")
                completed.append(pair)
    return completed


def summarize(pairs):
    common = [pair for pair in pairs if all(row["pass"] and not row["usage"]["uncertain"] for row in pair.values())]
    scorable = [pair for pair in pairs if all(row["sealed"] in {"red", "green"} and not row["technical_error"]
                                              for row in pair.values())]
    return {
        "complete_pairs": len(pairs),
        "scorable_pairs": len(scorable),
        "both_green_counted_pairs": len(common),
        "by_arm": {
            arm: {"runs": len(pairs), "working_green": sum(pair[arm]["working"] == "green" for pair in pairs),
                  "sealed_green": sum(pair[arm]["sealed"] == "green" for pair in pairs),
                  "passes": sum(pair[arm]["pass"] for pair in pairs),
                  "usage": {key: sum(pair[arm]["usage"][key] for pair in pairs)
                            for key in ("calls", "input", "output", "tokens", "uncertain")},
                  "both_green_tokens": sum(pair[arm]["usage"]["tokens"] for pair in common) if common else None}
            for arm in ARMS
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true", help="Run Bubblewrap preflight with scripted responses")
    mode.add_argument("--run-local", action="store_true", help="Use the local Ollama loopback endpoint")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--repeats", type=int, choices=(1, 2), default=1)
    args = parser.parse_args()
    if args.run_local != (args.out is not None):
        parser.error("Supply a fresh --out only with --run-local")
    sandbox = base.Sandbox()
    sandbox.check()
    plan = {"mode": "local" if args.run_local else "scripted_preflight", "model": base.MODEL,
            "arms": ARMS, "planned_passages": len(ARMS) * len(base.FIXTURES) * args.repeats,
            "max_real_calls": len(ARMS) * len(base.FIXTURES) * args.repeats if args.run_local else 0,
            "calls_per_passage": 1, "context": base.CONTEXT, "output_cap": 1800, "timeout": TIMEOUT,
            "score_scope": "worker_only", "usd_cap": 0}
    with (args.out.open("x", encoding="utf-8") if args.out else nullcontext(sys.stdout)) as output:
        base.emit(output, {"plan": plan})
        pairs = study(sandbox, output, args.repeats, args.run_local)
        if args.run_local:
            base.emit(output, {"summary": summarize(pairs)})
        else:
            base.emit(output, {"preflight": {"pairs": len(pairs), "real_calls": 0,
                                             "forbidden_path_rejected": True, "invalid_native_counted": True}})


if __name__ == "__main__":
    main()
