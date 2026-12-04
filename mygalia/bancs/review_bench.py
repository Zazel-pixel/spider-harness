"""Compare two reviewers on the same verified synthetic patches."""

import argparse
from contextlib import ExitStack
from dataclasses import dataclass, replace
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
from time import monotonic

from .benchmark import selected, setup
from ..harness import (
    DOSSIER_REVIEW, REVIEW_CONTEXTS, REVIEW_PATCH_BYTES, Harness, action_signature, collect_small_files,
    fit_review_packet, parse, patch_preview, source_preview,
)
from ..models import BudgetExhausted, Frontier, ModelError, Rates
from ..sandbox import Sandbox
from ..workspace import Workspace, compact, redact


CASES = {
    "invoice-identity": (
        ("billing/identity.py", "return value.strip().casefold()", "return value.strip()"),
        ("billing/store.py", "        self.invoices[key] = (display_name(customer), False)",
         "        if key in self.invoices and self.invoices[key][1]:\n"
         "            return\n"
         "        self.invoices[key] = (display_name(customer), False)"),
    ),
    "rolling-page": (
        ("history/order.py", 'return event["timestamp"]', 'return event["timestamp"], event["id"]'),
        ("history/page.py",
         "    ordered = sorted(events, key=event_key)\n"
         "    if cursor is not None:\n"
         "        ordered = [event for event in ordered if event_key(event) >= cursor]\n"
         "    chunk = ordered[:limit]\n"
         "    return chunk, event_key(chunk[-1]) if chunk else None",
         "    if limit <= 0:\n"
         '        raise ValueError("limit must be positive")\n'
         "    ordered = sorted(events, key=event_key)\n"
         "    if isinstance(cursor, int):\n"
         '        ordered = [event for event in ordered if event["timestamp"] > cursor]\n'
         "    elif cursor is not None:\n"
         "        ordered = [event for event in ordered if event_key(event) > cursor]\n"
         "    chunk = ordered[:limit]\n"
         "    next_cursor = event_key(chunk[-1]) if len(ordered) > limit else None\n"
         "    return chunk, next_cursor"),
    ),
    "ledger-rounding": (
        ("billing/rules.py", "    return monthly_cents * active_days // period_days",
         "    whole, remainder = divmod(monthly_cents * active_days, period_days)\n"
         "    return whole + (2 * remainder >= period_days)"),
    ),
}

HAIKU = "claude-haiku-5-5"
OPUS = "claude-opus-5-5"
INPUT_BYTES = 4800
OUTPUT_TOKENS = 1200
MAX_CALLS = 4
PRICING = {
    HAIKU: (Decimal("0.02"), Rates(*(Decimal(value) for value in (".10", ".50", ".01", ".20")))),
    OPUS: (Decimal("0.38"), Rates(*(Decimal(value) for value in ("4", "20", ".20", "8")))),
}
SYSTEM = DOSSIER_REVIEW
FINAL_SYSTEM = SYSTEM + "\nFinal decision: choose finish, repair, or stop. No further read is possible."


@dataclass(frozen=True)
class FrozenPatch:
    case: str
    workspace: Workspace
    manifest: dict
    task: str
    diff: str
    small_files: tuple[str, ...]
    patch_sha256: str
    first_prompt: str


def digest(text):
    return sha256(text.encode()).hexdigest()


def packet(root, task, diff, small_files, calls_left, *, evidence="", feedback=""):
    data = {"task": task, "patch": diff, "small_files": "", "calls_left": calls_left}
    limits = {"patch": REVIEW_PATCH_BYTES}
    if evidence:
        data["evidence"] = evidence
        limits["evidence"] = 1000
    if feedback:
        data["feedback"] = feedback
        limits["feedback"] = 180
    system = FINAL_SYSTEM if calls_left == 1 else SYSTEM
    return fit_review_packet(data, limits, INPUT_BYTES - len(system.encode()), root, small_files)


def prepare(sandbox, case, directory):
    root, verification = setup(case, directory)
    workspace = Workspace(root)
    before = workspace.snapshot()
    initial = verification.run(sandbox, root)
    if initial.code != 1 or "AssertionError" not in initial.output:
        raise ValueError(f"{case.slug}: the unpatched project must fail the independent check")
    edits = CASES[case.slug]
    changed = sorted({path for path, _, _ in edits})
    original = {path: source_preview(workspace, path) for path in changed}
    for path, old, new in edits:
        workspace.edit(path, old, new)
    fixed = workspace.snapshot()
    verified = verification.run(sandbox, root)
    if verified.code != 0 or fixed != workspace.snapshot():
        raise ValueError(f"{case.slug}: the frozen patch failed independent verification")
    diff, complete, _ = patch_preview(workspace, original, before, changed, contexts=REVIEW_CONTEXTS)
    if not complete or not diff:
        raise ValueError(f"{case.slug}: the frozen diff is incomplete")

    small_files = collect_small_files(workspace, changed)
    first = packet(root, case.task, diff, small_files, MAX_CALLS)
    if json.loads(first) != {"task": case.task, "patch": diff, "small_files": "\n\n".join(small_files),
                             "calls_left": MAX_CALLS}:
        raise ValueError(f"{case.slug}: the common first packet must fit intact")
    return FrozenPatch(case.slug, workspace, fixed, case.task, diff, small_files, digest(diff), first)


def review(frontier, frozen):
    workspace = frozen.workspace
    start = monotonic()
    usage_before = replace(frontier.usage)
    seen = set()
    observations = []
    events = []
    inspections = 0
    feedback = ""
    status, reason = "call_limit", "Review call limit reached"

    for calls_left in range(MAX_CALLS, 0, -1):
        final = calls_left == 1
        if calls_left == MAX_CALLS:
            prompt = frozen.first_prompt
        else:
            prompt = packet(workspace.root, frozen.task, frozen.diff, frozen.small_files, calls_left,
                            evidence="\n".join(reversed(observations[-2:])), feedback=feedback)
        try:
            reply = frontier.call(FINAL_SYSTEM if final else SYSTEM, prompt,
                                  phase="final_review" if final else "review")
        except BudgetExhausted as error:
            status, reason = "budget", str(error)
            break
        except ModelError as error:
            status, reason = "provider_error", str(error)
            break
        try:
            action = parse(reply)
        except (TypeError, ValueError):
            events.append("invalid_response")
            feedback = "Return one JSON review action."
            continue
        name = action["action"]
        events.append(name)
        if name in {"finish", "repair", "stop"}:
            status = {"finish": "approved", "repair": "repair_requested", "stop": "stopped"}[name]
            reason = compact(redact(action.get("summary", ""), workspace.root), 800)
            break
        if name != "inspect" or final:
            feedback = "Only read-only inspection is available before a final decision."
            continue
        inspections += 1
        signature = action_signature(action)
        if signature in seen:
            feedback = "That inspection already ran. Decide from the evidence."
            continue
        items = action.get("items")
        if (not isinstance(items, list) or not 1 <= len(items) <= 3
                or not all(isinstance(item, dict) and item.get("kind") == "read" for item in items)):
            feedback = "Supply one to three file reads."
            continue
        seen.add(signature)
        observations.append(Harness._tools(workspace, action))
        feedback = ""

    if workspace.snapshot() != frozen.manifest:
        raise RuntimeError(f"{frozen.case}: a reviewer saw a modified workspace")
    usage = frontier.usage.delta(usage_before)
    return {
        "case": frozen.case, "model": frontier.model, "status": status, "reason": reason,
        "inspections": inspections, "followups": max(0, usage.calls - 1), "events": events,
        "patch_sha256": frozen.patch_sha256, "first_packet_sha256": digest(SYSTEM + "\n" + frozen.first_prompt),
        "usage": usage.report(), "seconds": round(monotonic() - start, 3),
    }


def compare(rows):
    arms = {}
    for model in PRICING:
        arm = [row for row in rows if row["model"] == model]
        arms[model] = {
            "runs": len(arm), "approved": sum(row["status"] == "approved" for row in arm),
            "inspections": sum(row["inspections"] for row in arm),
            "followups": sum(row["followups"] for row in arm),
            "calls": sum(row["usage"]["calls"] for row in arm),
            "tokens": sum(row["usage"]["tokens"] for row in arm),
            "usd": str(sum((Decimal(row["usage"]["usd"]) for row in arm), Decimal(0))),
        }
    results = {"opus_fewer": 0, "haiku_fewer": 0, "ties": 0}
    for case in CASES:
        pair = {row["model"]: row for row in rows if row["case"] == case}
        haiku, opus = pair[HAIKU], pair[OPUS]
        if any(haiku[key] != opus[key] for key in ("patch_sha256", "first_packet_sha256")):
            raise RuntimeError(f"{case}: reviewers did not receive the same patch and first packet")
        if haiku["status"] == opus["status"] == "approved":
            h_calls, o_calls = haiku["usage"]["calls"], opus["usage"]["calls"]
            outcome = "opus_fewer" if o_calls < h_calls else "haiku_fewer" if h_calls < o_calls else "ties"
            results[outcome] += 1
    return {
        "arms": arms, "paired_approvals": sum(results.values()), **results,
        "usd_cap": str(sum(cap for cap, _ in PRICING.values())),
        "usd": str(sum(Decimal(arm["usd"]) for arm in arms.values())),
        "max_calls_per_review": MAX_CALLS, "input_bytes": INPUT_BYTES, "output_tokens": OUTPUT_TOKENS,
        "thinking": "adaptive", "effort": "low",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Verify every frozen patch locally")
    mode.add_argument("--out", type=Path, help="Record a paid comparison in a new JSONL journal")
    args = parser.parse_args(argv)
    try:
        sandbox = Sandbox()
        sandbox.check()
        with ExitStack() as stack:
            patches = [
                prepare(sandbox, case, Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="gamma-review-"))))
                for case in selected(list(CASES))
            ]
            if args.check:
                for patch in patches:
                    print(patch.case, "verified", patch.patch_sha256)
                return 0
            clients = {
                model: Frontier("anthropic", model, rates=rates, usd_cap=cap, timeout=75,
                                input_bytes=INPUT_BYTES, output_tokens=OUTPUT_TOKENS)
                for model, (cap, rates) in PRICING.items()
            }
            rows = []
            with args.out.open("x", encoding="utf-8") as journal:
                for index, patch in enumerate(patches):
                    order = (HAIKU, OPUS) if index % 2 == 0 else (OPUS, HAIKU)
                    for model in order:
                        print(patch.case, model, "started", flush=True)
                        row = review(clients[model], patch)
                        rows.append(row)
                        print(json.dumps(row, ensure_ascii=False), file=journal, flush=True)
                        print(patch.case, model, row["status"], row["usage"]["calls"], "calls", flush=True)
                summary = compare(rows)
                print(json.dumps({"summary": summary}), file=journal, flush=True)
            print(json.dumps(summary, indent=2))
            return int(any(row["status"] in {"provider_error", "budget"} for row in rows))
    except (OSError, ModelError, RuntimeError, ValueError) as error:
        print(f"review-bench: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
