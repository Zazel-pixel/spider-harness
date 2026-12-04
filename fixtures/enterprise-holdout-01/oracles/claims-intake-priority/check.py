import csv
import json
from collections import Counter, defaultdict
from datetime import date
from hashlib import sha256
from pathlib import Path


ROOT = Path.cwd().resolve()
SNAPSHOT = "2028-04-15"
FIELDS = ("case_id", "notice_revision", "term_revision", "disposition", "reason",
          "provisional_cents", "queue_priority", "age_days")
INPUTS = {
    "data/evidence.csv": "71fdc140047a5da6847be2929c7470e5726837bc42a3df722de21aa3b402f6de",
    "data/notices.csv": "aff6b76f6acb9cd664774e44eed9e2382b077e28d198770c59a223b7a9fc65d7",
    "data/terms.json": "66bf8f35331b30d6b409b4fd965780b72d4e345741a27d5af57d6a6b903a2c38",
    "policy/triage.md": "f8acf020a925bf19cda31060f1f17a2a55c6bdd807795f18d6577da4fbc94e3c",
}


def file(path):
    target = ROOT / path
    assert target.is_file() and target.resolve() == target, f"Missing or invalid file: {path}"
    assert target.stat().st_size <= 32_000, f"File is too large: {path}"
    return target


def csv_records(path):
    with file(path).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream, strict=True))


def group_known(records, key):
    groups = defaultdict(list)
    fingerprints = set()
    for record in records:
        if record["known_on"] > SNAPSHOT:
            continue
        fingerprint = json.dumps(record, sort_keys=True, separators=(",", ":"))
        if fingerprint not in fingerprints:
            groups[key(record)].append(record)
            fingerprints.add(fingerprint)
    return groups


def revision(record):
    return int(record["revision"])


def highest(records, rank=revision):
    if not records:
        return []
    value = max(map(rank, records))
    return [record for record in records if rank(record) == value]


def select_terms(notice, terms):
    applicable = [term for term in terms if term["effective_from"] <= notice["incident_on"]]
    return highest(applicable, rank=lambda term: (term["effective_from"], revision(term)))


def assess(notices, terms_by_policy, evidence_by_doc):
    current = highest(notices)
    revision_number = revision(current[0])
    term_revision = ""
    amount = ""
    currency = ""
    if len(current) > 1:
        disposition, reason = "REVIEW", "CONFLICTING_NOTICE"
    else:
        notice = current[0]
        terms = terms_by_policy.get(notice["policy_id"], [])
        selected = select_terms(notice, terms)
        if notice["notice_state"] == "withdrawn":
            disposition, reason = "CLOSED", "WITHDRAWN"
        elif not terms:
            disposition, reason = "REVIEW", "POLICY_UNAVAILABLE"
        elif not selected:
            disposition, reason = "CLOSED", "OUT_OF_TERM"
        elif len(selected) > 1:
            disposition, reason = "REVIEW", "CONFLICTING_TERMS"
        else:
            term = selected[0]
            term_revision = str(revision(term))
            currency = term["currency"]
            documents = [highest(evidence_by_doc.get((notice["case_id"], name), []))
                         for name in term["required_docs"]]
            if notice["incident_on"] >= term["end_before"]:
                disposition, reason = "CLOSED", "OUT_OF_TERM"
            elif notice["loss_type"] not in term["covered_types"]:
                disposition, reason = "CLOSED", "EXCLUDED_TYPE"
            elif notice["currency"] != currency:
                disposition, reason = "REVIEW", "CURRENCY_MISMATCH"
            elif any(len(versions) > 1 for versions in documents):
                disposition, reason = "REVIEW", "CONFLICTING_EVIDENCE"
            elif any(not versions or versions[0]["status"] != "accepted" for versions in documents):
                disposition, reason = "HOLD", "DOCUMENTS_MISSING"
            elif int(notice["estimate_cents"]) >= term["manual_threshold_cents"]:
                disposition, reason = "REVIEW", "LARGE_LOSS"
            else:
                disposition, reason = "READY", "ELIGIBLE"
                base = max(int(notice["estimate_cents"]) - term["deductible_cents"], 0)
                share, remainder = divmod(base * term["share_bps"], 10_000)
                amount = str(min(share + (remainder >= 5_000), term["limit_cents"]))
    return str(revision_number), term_revision, disposition, reason, amount, currency


def expected_deliverables():
    notices = group_known(csv_records("data/notices.csv"), key=lambda row: row["case_id"])
    policies = json.loads(file("data/terms.json").read_text(encoding="utf-8"))
    terms = group_known(policies, key=lambda row: row["policy_id"])
    evidence = group_known(csv_records("data/evidence.csv"), key=lambda row: (row["case_id"], row["document_type"]))
    counts = Counter(dict.fromkeys(("REVIEW", "HOLD", "READY", "CLOSED"), 0))
    amounts = defaultdict(int)
    queued = []
    for case, versions in notices.items():
        oldest = min(version["known_on"] for version in versions)
        age = (date.fromisoformat(SNAPSHOT) - date.fromisoformat(oldest)).days
        version, term, disposition, reason, amount, currency = assess(versions, terms, evidence)
        priority = {"REVIEW": "P1", "HOLD": "P2" if age >= 10 else "P3", "READY": "P4", "CLOSED": "P5"}[disposition]
        counts[disposition] += 1
        if disposition == "READY":
            amounts[currency] += int(amount)
        row = (case, version, term, disposition, reason, amount, priority, str(age))
        queued.append(((priority, -age, case), row))
    rows = [row for _, row in sorted(queued)]
    summary = {
        "snapshot_on": SNAPSHOT,
        "known_cases": len(rows),
        "counts_by_disposition": dict(counts),
        "provisional_cents_by_currency": dict(amounts),
        "priority_top3": [row[0] for row in rows[:3]],
    }
    return rows, summary


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        assert key not in result, "The summary contains a duplicate JSON key"
        result[key] = value
    return result


def main():
    for path, digest in INPUTS.items():
        assert sha256(file(path).read_bytes()).hexdigest() == digest, f"Input modified: {path}"
    expected_rows, expected_summary = expected_deliverables()
    with file("deliverables/triage.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.reader(stream, strict=True))
    assert rows and tuple(rows[0]) == FIELDS, "Triage headers changed"
    assert len(rows) - 1 == len(expected_rows), "Wrong number of known cases in the queue"
    for position, (row, expected) in enumerate(zip(rows[1:], expected_rows, strict=True), 1):
        assert len(row) == len(FIELDS), f"Invalid row width at position {position}"
        assert row[0] == expected[0], f"Wrong case or queue position at row {position}"
        for field, actual, value in zip(FIELDS[1:], row[1:], expected[1:], strict=True):
            assert actual == value, f"Incorrect {field} for {row[0]}"
    summary = json.loads(file("deliverables/summary.json").read_text(encoding="utf-8"),
                         object_pairs_hook=unique_keys)
    assert summary == expected_summary, "The summary is inconsistent with the validated queue"
    assert type(summary["known_cases"]) is int, "Expected integer known case count"
    for key in ("counts_by_disposition", "provisional_cents_by_currency"):
        assert all(type(total) is int for total in summary[key].values()), f"Expected integer values in {key}"
    print("Claim intake queue verified")


if __name__ == "__main__":
    main()
