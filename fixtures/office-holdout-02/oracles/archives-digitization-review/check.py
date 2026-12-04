"""Independently replay face-level QC events and reconcile the archive report."""

from collections import defaultdict
import csv
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path


ROOT = Path.cwd().resolve()
INPUTS = {'data/captures.csv': 'b0783aa8824d38caee00683f50e3af08be031ce6c7f326e76388eb47cbe38f3f',
 'data/catalog.json': '1dabe242bc1ef9a905a5832cc4d91b71d820089d4911ada5394553db8980be72',
 'policy/digitization.md': '7ac2a94216c74e06a40c221702e7228724c55974da67546b990dcab082147dcb'}
CUTOFF = "11:30"
HEADER = ["ref", "collection", "status", "ready_faces", "required_faces"]
STATUSES = ("READY", "REVIEW", "REJECT", "WAIT")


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


def current_face(records):
    if not records:
        return "missing"
    rev = max(int(record["rev"]) for record in records)
    latest = {tuple(sorted(record.items())) for record in records if int(record["rev"]) == rev}
    if len(latest) != 1:
        return "conflict"
    return dict(latest.pop())["qc"]


def replay():
    catalog = json.loads(read("data/catalog.json"), object_pairs_hook=unique)
    grouped = defaultdict(list)
    for row in csv.DictReader(StringIO(read("data/captures.csv").decode()), strict=True):
        if row["known"] <= CUTOFF:
            grouped[row["ref"], row["face"]].append(row)
    ready = []
    conflicts = []
    by_collection = {}
    output = []
    for item in sorted(catalog, key=lambda row: row["ref"]):
        identifier, collection, faces = item["ref"], item["collection"], item["faces"]
        statuses = {}
        for face in faces:
            statuses[face] = current_face(grouped[identifier, face])
            if statuses[face] == "conflict":
                conflicts.append(f"{identifier}:{face}")
        values = list(statuses.values())
        if "conflict" in values:
            status = "REVIEW"
        elif "fail" in values:
            status = "REJECT"
        elif any(value != "ok" for value in values):
            status = "WAIT"
        else:
            status = "READY"
            ready.append(identifier)
        by_collection.setdefault(collection, dict.fromkeys(STATUSES, 0))[status] += 1
        output.append([identifier, collection, status, str(values.count("ok")), str(len(faces))])
    return output, {"as_of": CUTOFF, "ready_items": ready, "conflicts": sorted(conflicts), "by_collection": by_collection}


def check():
    for path, digest in INPUTS.items():
        assert sha256(read(path)).hexdigest() == digest, f"Original input changed: {path}"
    rows, summary = replay()
    try:
        actual = list(csv.reader(StringIO(read("deliverables/triage.csv").decode()), strict=True))
    except (csv.Error, UnicodeError) as error:
        raise AssertionError("Invalid archive CSV") from error
    assert actual and actual[0] == HEADER, "CSV header changed"
    assert len(actual) == len(rows) + 1, "Wrong number of catalog items"
    for index, (received, expected) in enumerate(zip(actual[1:], rows), 2):
        assert received == expected, f"Archive row {index} is incorrect or out of order"
    try:
        actual_summary = json.loads(read("deliverables/summary.json"), object_pairs_hook=unique)
    except ValueError as error:
        raise AssertionError("Invalid summary JSON") from error
    assert json.dumps(actual_summary, sort_keys=True) == json.dumps(summary, sort_keys=True), (
        "Summary lists, collection totals, zeros or cutoff are incorrect"
    )


if __name__ == "__main__":
    check()
    print("Independent digitization reconciliation passed.")
