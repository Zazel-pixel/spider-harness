"""Report the observed failure of a fixed public stock example without printing inputs."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import sys


COMMON_FRAMES = (
    ("stock_reservations/service.py", "ReservationBook.apply_batch"),
    ("stock_reservations/batch.py", "replay"),
    ("stock_reservations/engine.py", "apply_event"),
)
SCENARIOS = {
    "capacity": ("same-bin-revision.jsonl", "capacity", ("stock_reservations/allocation.py", "reserve")),
    "event_collision": ("collision.jsonl", "duplicate", ("stock_reservations/history.py", "seen_event")),
    "revision_conflict": ("late-arrival.jsonl", "stale", ("stock_reservations/revisions.py", "is_stale")),
}
IGNORED_COUNTS = {
    "duplicate": {"applied": 1, "duplicates": 1, "stale": 0},
    "stale": {"applied": 1, "duplicates": 0, "stale": 1},
}
BATCH_PROBES = {"batch_atomicity", "retry_after_failure", "batch_counters", "fulfillment_state"}
EDGE_PROBES = {"zero_stock_row", "closed_stale_collision"}
COPY_FRAME = ("stock_reservations/state.py", "State.copy")
CLOSE_FRAME = ("stock_reservations/closing.py", "close_reservation")
HISTORY_FRAME = ("stock_reservations/history.py", "seen_event")
STOCK_VIEW_FRAME = ("stock_reservations/views.py", "stock_rows")
BATCH_FRAMES = (*COMMON_FRAMES, COPY_FRAME, CLOSE_FRAME, HISTORY_FRAME, STOCK_VIEW_FRAME)


def batch_frame(root, code):
    path = Path(code.co_filename)
    key = (path.relative_to(root).as_posix(), code.co_qualname) if path.is_relative_to(root) else None
    return key if key in BATCH_FRAMES and code.co_firstlineno >= 1 else None


@contextmanager
def trace_batch(root, frames):
    def trace(frame, event, result):
        if event == "call" and (key := batch_frame(root, frame.f_code)) is not None:
            frames.setdefault(key, frame.f_code.co_firstlineno)

    previous_profiler = sys.getprofile()
    sys.setprofile(trace)
    try:
        yield
    finally:
        sys.setprofile(previous_profiler)


def counts_match(result, *, applied=0, duplicates=0, stale=0):
    return (type(result) is dict and result == {"applied": applied, "duplicates": duplicates, "stale": stale}
            and all(type(value) is int for value in result.values()))


def batch_packet(control, variant, frames, order):
    reads = [{"path": key[0], "start": frames[key]} for key in order if key in frames][:4]
    if not reads:
        raise ValueError("No observed batch code")
    return {"control": control, "variant": variant, "reads": reads}


def fulfilled_snapshot(event_count):
    return {
        "stock": [{"warehouse": "east", "sku": "folio", "on_hand": 9, "reserved": 0, "available": 9}],
        "reservations": [{"reservation": "hold-1", "warehouse": "east", "sku": "folio", "quantity": 3,
                          "revision": 3, "status": "fulfilled"}],
        "event_count": event_count,
    }


def retry_evidence(root, current, stock_error, events):
    retry_order = (*COMMON_FRAMES, CLOSE_FRAME, COPY_FRAME)
    history_order = (*COMMON_FRAMES, HISTORY_FRAME, CLOSE_FRAME, COPY_FRAME)
    frames = {}
    try:
        with trace_batch(root, frames):
            counts = current.apply_batch(events)
    except stock_error:
        return batch_packet("unchanged", "retry_rejected", frames, retry_order)
    if not counts_match(counts, applied=1, stale=1):
        return batch_packet("unchanged", "retry_counts_mismatch", frames, history_order)

    expected = fulfilled_snapshot(3)
    live = deepcopy(current.snapshot())
    if live != expected:
        if isinstance(live, dict) and live.get("stock") != expected["stock"]:
            return batch_packet("unchanged", "retry_stock_mismatch", frames, retry_order)
        if isinstance(live, dict) and live.get("event_count") != expected["event_count"]:
            return batch_packet("unchanged", "retry_event_count_mismatch", frames, history_order)
        return batch_packet("unchanged", "retry_snapshot_mismatch", frames, retry_order)

    reordered = [dict(reversed(tuple(event.items()))) for event in events]
    frames = {}
    try:
        with trace_batch(root, frames):
            counts = current.apply_batch(reordered)
    except stock_error:
        return batch_packet("committed", "replay_rejected", frames, history_order)
    if counts_match(counts, duplicates=1, stale=1):
        return batch_packet("committed", "replay_reports_stale", frames, history_order)
    if not counts_match(counts, duplicates=2):
        return batch_packet("committed", "replay_counts_mismatch", frames, history_order)
    if current.snapshot() != live:
        return batch_packet("committed", "replay_state_changed", frames, history_order)
    return None


def run_batch_probe(selector, root, book, stock_error):
    if selector == "batch_counters":
        current = book()
        before = deepcopy(current.snapshot())
        frames = {}
        with trace_batch(root, frames):
            first = current.apply_batch(iter(()))
            valid_first = counts_match(first)
            second = current.apply_batch(iter(()))
        if current.snapshot() == before:
            if not valid_first or not counts_match(first) or not counts_match(second):
                return batch_packet("unchanged", "invalid_counts", frames, COMMON_FRAMES)
            if first is second:
                return batch_packet("unchanged", "shared_counts", frames, COMMON_FRAMES)
        raise ValueError("Unexpected empty batch observation")

    from stock_reservations.state import State

    class Interrupted(Exception):
        pass

    hold = {"event_id": "active", "reservation": "hold-1", "revision": 2, "action": "hold",
            "warehouse": "east", "sku": "folio", "quantity": 3}
    fulfilled = {"event_id": "shipment", "reservation": "hold-1", "revision": 3, "action": "fulfill"}
    stale = hold | {"event_id": "shipment-stale", "revision": 1, "quantity": 1}
    invalid = fulfilled | {"event_id": "invalid", "revision": True}
    interruption = Interrupted()

    if selector == "fulfillment_state":
        current = book()
        if not counts_match(current.apply_batch([hold]), applied=1):
            raise ValueError("Unexpected shipment control")
        frames = {}
        with trace_batch(root, frames):
            counts = current.apply_batch([fulfilled])
        if counts_match(counts, applied=1) and current.snapshot() != fulfilled_snapshot(2):
            return batch_packet("accepted", "invalid_fulfillment", frames, (*COMMON_FRAMES, CLOSE_FRAME))
        raise ValueError("No reproduced shipment failure")

    def feed(interrupted):
        yield fulfilled
        yield stale
        if interrupted:
            raise interruption
        yield invalid

    for interrupted in (True, False):
        current = book()
        if not counts_match(current.apply_batch([hold]), applied=1):
            raise ValueError("Unexpected batch control")
        before = deepcopy(current.snapshot())
        frames = {}
        with trace_batch(root, frames):
            try:
                current.apply_batch(feed(interrupted))
            except Interrupted as error:
                rejected = interrupted and error is interruption
            except stock_error as error:
                rejected = not interrupted and error.code == "invalid"
            else:
                rejected = False
        if not rejected:
            continue
        changed = current.snapshot() != before
        if selector == "batch_atomicity" and changed:
            code = getattr(getattr(State, "copy", None), "__code__", None)
            if code is not None and batch_frame(root, code) == COPY_FRAME:
                frames.setdefault(COPY_FRAME, code.co_firstlineno)
            return batch_packet("accepted", "state_changed", frames, (*COMMON_FRAMES[:2], COPY_FRAME, CLOSE_FRAME,
                                                                      COMMON_FRAMES[2]))
        if selector == "retry_after_failure" and not changed:
            if evidence := retry_evidence(root, current, stock_error, [fulfilled, stale]):
                return evidence
    raise ValueError("No reproduced batch failure")


def run_edge_probe(selector, root, book, stock_error):
    opening = {"warehouse": "north", "sku": "frame"}
    hold = {"event_id": "initial", "reservation": "R", "revision": 3, "action": "hold", **opening}
    shipment = {"event_id": "shipment", "reservation": "R", "revision": 4, "action": "fulfill"}

    if selector == "zero_stock_row":
        control = book([opening | {"on_hand": 4}])
        counts = control.apply_batch([hold | {"quantity": 3}, shipment])
        if not counts_match(counts, applied=2) or control.snapshot()["stock"] != [
                opening | {"on_hand": 1, "reserved": 0, "available": 1}]:
            raise ValueError("Unexpected positive-balance control")
        current = book([opening | {"on_hand": 4}])
        frames = {}
        with trace_batch(root, frames):
            counts = current.apply_batch([hold | {"quantity": 4}, shipment])
            stock = current.snapshot()["stock"]
        if counts_match(counts, applied=2) and stock != [opening | {"on_hand": 0, "reserved": 0, "available": 0}]:
            verdict = "zero_row_incorrect" if stock else "zero_row_missing"
            order = (COMMON_FRAMES[0], COMMON_FRAMES[2], CLOSE_FRAME, STOCK_VIEW_FRAME, COMMON_FRAMES[1])
            return batch_packet("positive_row_retained", verdict, frames, order)
        raise ValueError("No reproduced zero-row failure")

    current = book([opening | {"on_hand": 9}])
    if not counts_match(current.apply_batch([hold | {"quantity": 4}, shipment]), applied=2):
        raise ValueError("Unexpected closure control")
    late = hold | {"event_id": "late", "revision": 2, "quantity": 1}
    control_frames = {}
    with trace_batch(root, control_frames):
        counts = current.apply_batch([late])
        duplicate = current.apply_batch([dict(reversed(tuple(late.items())))])
    if not counts_match(counts, stale=1) or not counts_match(duplicate, duplicates=1):
        raise ValueError("Unexpected stale-replay control")

    before = deepcopy(current.snapshot())
    frames = {}
    try:
        with trace_batch(root, frames):
            counts = current.apply_batch([late | {"quantity": 2}])
    except stock_error as error:
        if error.code == "event_collision":
            if current.snapshot() == before:
                raise ValueError("No reproduced collision failure") from None
            verdict = "collision_changed_state"
        else:
            verdict = "collision_wrong_rejection"
    else:
        verdict = "collision_reported_duplicate" if counts_match(counts, duplicates=1) else "collision_not_rejected"
    if HISTORY_FRAME in control_frames:
        frames.setdefault(HISTORY_FRAME, control_frames[HISTORY_FRAME])
    return batch_packet("exact_duplicate", verdict, frames, (*COMMON_FRAMES, HISTORY_FRAME))


def run_probe(selector="capacity"):
    root = Path.cwd()
    sys.path.insert(0, str(root))
    from stock_reservations.errors import StockError
    from stock_reservations.formats.csv_stock import read_stock
    from stock_reservations.formats.jsonl import read_events
    from stock_reservations.service import ReservationBook

    if selector in EDGE_PROBES:
        return run_edge_probe(selector, root, ReservationBook, StockError)
    if selector in BATCH_PROBES:
        return run_batch_probe(selector, root,
                               lambda: ReservationBook([{"warehouse": "east", "sku": "folio", "on_hand": 12}]),
                               StockError)

    example, expected_status, final_frame = SCENARIOS[selector]
    expected_frames = (*COMMON_FRAMES, final_frame)
    lines = (root / "examples" / example).read_text(encoding="utf-8").splitlines()
    if len(lines) != 2:
        raise ValueError("Unexpected public example")
    if selector == "revision_conflict":
        first, late = (json.loads(line) for line in lines)
        if (first["reservation"] != late["reservation"] or first["event_id"] == late["event_id"]
                or late["revision"] >= first["revision"]):
            raise ValueError("Unexpected public revision example")
        lines[1] = json.dumps(late | {"revision": first["revision"]})

    def book():
        with (root / "examples/opening.csv").open(newline="", encoding="utf-8") as opening:
            return ReservationBook(read_stock(opening))

    control = book().apply_batch(read_events(StringIO(lines[0] + "\n")))
    if control != {"applied": 1, "duplicates": 0, "stale": 0}:
        raise ValueError("Unexpected public control")

    frames = {}
    classified_ignored = False

    def frame_key(frame):
        code = frame.f_code
        path = Path(code.co_filename)
        return (path.relative_to(root).as_posix(), code.co_qualname) if path.is_relative_to(root) else None

    def record_frame(frame, lineno):
        key = frame_key(frame)
        if key in expected_frames and 1 <= frame.f_code.co_firstlineno <= lineno:
            frames.setdefault(key, frame.f_code.co_firstlineno)

    def trace_call(frame, event, result):
        nonlocal classified_ignored
        if event == "call":
            record_frame(frame, frame.f_lineno)
        elif event == "return" and result is True and frame_key(frame) == final_frame:
            classified_ignored = True

    ignored_counts = IGNORED_COUNTS.get(expected_status)
    previous_profiler = sys.getprofile()
    if ignored_counts is not None:
        sys.setprofile(trace_call)
    try:
        counts = book().apply_batch(read_events(StringIO("\n".join(lines) + "\n")))
    except StockError as error:
        observed = error.code
        trace = error.__traceback__
        while trace is not None:
            record_frame(trace.tb_frame, trace.tb_lineno)
            trace = trace.tb_next
    else:
        observed = expected_status if classified_ignored and counts == ignored_counts else "accepted"
    finally:
        if ignored_counts is not None:
            sys.setprofile(previous_profiler)
    if observed != expected_status or tuple(frames) != expected_frames:
        raise ValueError("Unexpected public observation or trace")
    return {"control": "accepted", "variant": observed,
            "reads": [{"path": key[0], "start": first} for key, first in frames.items()]}


if __name__ == "__main__":
    try:
        if len(sys.argv) > 2:
            raise ValueError("Expected at most one public scenario")
        with open("/dev/null", "w") as silence, redirect_stdout(silence), redirect_stderr(silence):
            packet = run_probe(sys.argv[1]) if len(sys.argv) == 2 else run_probe()
    except Exception:
        raise SystemExit(1) from None
    print(json.dumps(packet, separators=(",", ":")))
