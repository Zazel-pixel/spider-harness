"""Independently replay synthetic batch revisions and capacity grants."""

from collections import defaultdict
import csv
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path


ROOT = Path.cwd().resolve()
INPUTS = {'data/caps.json': '8933fa7d80d46e853daa41e607587528fc8f49a3e9b697b7466ed206024a3110',
 'data/stock.csv': '7e7ef23b48de6367ec02c6645e03409aa72c51e0dbda857eeda13203f7dbc13a',
 'policy/dispatch.md': '9dceb4ac69a4e3c61237495fae490b110ca3cb34dc268c6cdb44ba7c4cb193d0'}
CUTOFF = "11:00"
HEADER = ["batch", "zone", "asked", "granted", "shortfall"]


def read(name, limit=4096):
    path = ROOT / name
    assert path.is_file() and path.resolve() == path, f"Missing or invalid file: {name}"
    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    assert len(content) <= limit, f"Unexpected size: {name}"
    return content


def unique(pairs):
    data = {}
    for key, value in pairs:
        assert key not in data, "Duplicate JSON field"
        data[key] = value
    return data


def replay():
    limits = {row["zone"]: row["cap"] for row in json.loads(read("data/caps.json"), object_pairs_hook=unique)}
    grouped = defaultdict(list)
    for row in csv.DictReader(StringIO(read("data/stock.csv").decode()), strict=True):
        if row["known"] <= CUTOFF:
            grouped[row["batch"]].append(row)
    conflicts = []
    ready = []
    for batch, rows in grouped.items():
        latest = max(int(row["rev"]) for row in rows)
        candidates = {tuple(sorted(row.items())) for row in rows if int(row["rev"]) == latest}
        if len(candidates) != 1:
            conflicts.append(batch)
            continue
        winner = dict(candidates.pop())
        if winner["status"] == "ready":
            ready.append(winner)
    ready.sort(key=lambda row: ({"U": 0, "S": 1}[row["band"]], row["batch"]))
    remaining = dict(limits)
    rows = []
    totals = {zone: {"granted": 0, "shortfall": 0} for zone in limits}
    for row in ready:
        zone = row["zone"]
        asked = int(row["qty"])
        granted = min(asked, remaining[zone])
        remaining[zone] -= granted
        shortfall = asked - granted
        totals[zone]["granted"] += granted
        totals[zone]["shortfall"] += shortfall
        rows.append([row["batch"], zone, str(asked), str(granted), str(shortfall)])
    return rows, {
        "cutoff": CUTOFF, "total_granted": sum(limits.values()) - sum(remaining.values()),
        "conflicts": sorted(conflicts), "zones": totals,
    }


def check():
    for path, digest in INPUTS.items():
        assert sha256(read(path)).hexdigest() == digest, f"Original input changed: {path}"
    rows, summary = replay()
    try:
        submitted = list(csv.reader(StringIO(read("deliverables/dispatch.csv").decode()), strict=True))
    except (csv.Error, UnicodeError) as error:
        raise AssertionError("Invalid dispatch CSV") from error
    assert submitted and submitted[0] == HEADER, "CSV header changed"
    assert len(submitted) == len(rows) + 1, "Wrong number of eligible dispatch rows"
    for index, (actual, expected) in enumerate(zip(submitted[1:], rows), 2):
        assert actual == expected, f"Dispatch row {index} is incorrect or out of allocation order"
    try:
        actual = json.loads(read("deliverables/summary.json"), object_pairs_hook=unique)
    except (ValueError, UnicodeError) as error:
        raise AssertionError("Invalid summary JSON") from error
    assert json.dumps(actual, sort_keys=True) == json.dumps(summary, sort_keys=True), (
        "Summary totals, zeros, cutoff or conflicts are incorrect"
    )


if __name__ == "__main__":
    check()
    print("Independent allocation and reconciliation passed.")
