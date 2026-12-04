"""Reconcile a written settlement pair independently from its calculation engine."""

from collections import defaultdict
from datetime import datetime, timezone
from email.errors import HeaderParseError
from email.headerregistry import Address
from io import StringIO
from itertools import accumulate
from string import Formatter
from unicodedata import category
import csv
import json
import re


_FIELDS = ("id", "rev", "distinct_winners", "state", "priority", "demand_cents", "proof_cents",
           "balance_before_cents")
_MIME = ("MIME-Version: 1.0", "Content-Type: text/plain; charset=UTF-8", "Content-Transfer-Encoding: 8bit")
_CONTROLS = {"Cc", "Cf", "Cs", "Zl", "Zp"}


class _AuditError(ValueError):
    pass


def _require(condition, reason):
    if not condition:
        raise _AuditError(reason)


def _integer(value, *, positive=False):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,13}", value):
        value = int(value)
    _require(type(value) is int and int(positive) <= value <= 10**12, "invalid_number")
    return value


def _text(value, maximum, *, multiline=False):
    _require(isinstance(value, str) and len(value) <= maximum and bool(value.strip())
             and len(value.encode()) <= maximum
             and all(category(char) not in _CONTROLS or (multiline and char == "\n") for char in value),
             "invalid_text")
    return value


def _instant(value):
    _require(isinstance(value, str) and len(value) <= 40, "invalid_instant")
    point = datetime.fromisoformat(value)
    _require(point.utcoffset() is not None, "invalid_instant")
    return point.astimezone(timezone.utc)


def _identity(value, maximum):
    """Keep whole-row identity including type and unmapped fields."""
    encoder = json.JSONEncoder(sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    parts = []
    for part in encoder.iterencode(value):
        _require(len(part) <= maximum, "input_limit")
        maximum -= len(part.encode())
        _require(maximum >= 0, "input_limit")
        parts.append(part)
    return "".join(parts)


def _groups(table, config, cutoff, partition, key_fields, *, revisioned):
    """Filter by partition/time then select the largest numeric revision in each group."""
    columns = config["columns"]
    _require(isinstance(table, (list, tuple)) and len(table) <= 512, "input_limit")
    ranked = defaultdict(dict)
    for row in table:
        _require(isinstance(row, dict) and len(row) <= 64, "invalid_row")
        if any(row[columns[field]] != value for field, value in partition.items()):
            continue
        if _instant(row[columns["known"]]) > cutoff:
            continue
        key = tuple(_text(row[columns[field]], 160) for field in key_fields)
        version = _integer(row[columns["rev"]]) if revisioned else 0
        ranked[key][_identity(row, 65536)] = (version, row)
    winners = {}
    for key, distinct in ranked.items():
        version = max(rank for rank, _ in distinct.values())
        winners[key] = (version, [row for rank, row in distinct.values() if rank == version])
    return winners


def _mandate(scope, tables, cutoff):
    config = scope["recipient"]
    partition = {field: scope["partition"][field] for field in ("tenant", "batch")}
    groups = _groups(tables[config["table"]], config, cutoff, partition, (), revisioned=True)
    revision, winners = groups.get((), (None, ()))
    _require(len(winners) == 1, "recipient")
    row, = winners
    columns = config["columns"]
    _require(row[columns["state"]] == config["authorized"], "recipient")
    address = _text(row[columns["address"]], 254)
    try:
        parsed = Address(addr_spec=address)
    except (ValueError, HeaderParseError):
        raise _AuditError("recipient") from None
    _require(bool(parsed.domain) and parsed.addr_spec == address, "recipient")
    return {"rev": revision, "known": row[columns["known"]], "state": config["authorized"],
            "distinct_winners": 1, "name": _text(row[columns["name"]], 160), "address": address}


def _proof_totals(scope, tables, cutoff, partition):
    config = scope["proofs"]
    columns = config["columns"]
    groups = _groups(tables[config["table"]], config, cutoff, partition, ("id", "piece"), revisioned=False)
    totals = defaultdict(int)
    for (identifier, _), (_, winners) in groups.items():
        _require(len(winners) == 1, "proof_conflict")
        row, = winners
        if _text(row[columns["state"]], 160) == config["validated"]:
            totals[identifier] += _integer(row[columns["amount"]], positive=True)
    return totals


def _claims(scope, tables, cutoff):
    config = scope["claims"]
    columns = config["columns"]
    partition = {field: scope["partition"][field] for field in ("tenant", "currency")}
    totals = _proof_totals(scope, tables, cutoff, partition)
    groups = _groups(tables[config["table"]], config, cutoff, partition, ("id",), revisioned=True)
    priorities = {value: index for index, value in enumerate(scope["priorities"])}
    decisions, claim_evidence, queue = {}, {}, []
    for (identifier,), (revision, winners) in groups.items():
        evidence = [identifier, revision, len(winners), None, None, None, None, None]
        claim_evidence[identifier] = evidence
        if len(winners) > 1:
            decisions[identifier] = ("conflict", 0)
            continue
        row, = winners
        state = _text(row[columns["state"]], 160)
        evidence[3] = state
        if state == config["withdrawn"]:
            decisions[identifier] = ("withdrawn", 0)
            continue
        _require(state == config["eligible"], "claim_state")
        proven = totals.get(identifier, 0)
        evidence[6] = proven
        if not proven:
            decisions[identifier] = ("missing", 0)
            continue
        priority = _text(row[columns["priority"]], 160)
        _require(priority in priorities, "claim_priority")
        demand = _integer(row[columns["amount"]], positive=True)
        evidence[4:6] = [priority, demand]
        queue.append((priorities[priority], identifier, demand, min(demand, proven)))

    queue.sort()
    budget = _integer(scope["budget"])
    # Cumulative candidate caps determine availability without trusting the receipt's rolling balance.
    prior_caps = accumulate((cap for _, _, _, cap in queue), initial=0)
    for (_, identifier, demand, cap), used in zip(queue, prior_caps):
        available = max(0, budget - used)
        granted = min(cap, available)
        claim_evidence[identifier][-1] = available
        if granted == demand:
            kind = "full"
        elif not granted:
            kind = "exhausted"
        else:
            kind = "proof_cap" if granted == cap else "envelope_cap"
        decisions[identifier] = (kind, granted)

    rows = []
    for identifier, (kind, amount) in sorted(decisions.items()):
        status, reason = scope["outcomes"][kind]
        rows.append({"id": identifier, "revision": claim_evidence[identifier][1], "status": status,
                     "amount": amount, "reason": reason})
    return rows, [claim_evidence[key] for key in sorted(claim_evidence)]


def _check_csv(scope, rows, text, csv_columns):
    columns = scope["columns"]
    _require(isinstance(text, str) and len(text) <= 32768 and len(text.encode()) <= 32768, "csv_limit")
    headers = next(csv.reader(StringIO(text, newline=""), strict=True), ())
    _require(len(headers) == len(columns) and set(headers) == columns.keys(), "csv_header")
    if csv_columns is not None:
        _require(isinstance(csv_columns, (list, tuple)) and headers == list(csv_columns), "csv_header")
    buffer = StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(headers)
    writer.writerows([row[columns[name]] for name in headers] for row in rows)
    _require(text == buffer.getvalue(), "csv_decisions")


def _expand(template, values, maximum, *, multiline=False):
    _text(template, maximum, multiline=multiline)
    for _, field, spec, conversion in Formatter().parse(template):
        if field is not None:
            _require(field in values and not spec and not conversion, "draft_template")
    return template.format_map(values)


def _check_draft(scope, rows, mandate, cutoff, text, layout, path):
    _require(isinstance(text, str) and len(text) <= 12000 and len(text.encode()) <= 12000, "draft_limit")
    _require(isinstance(path, str) and path == layout["path"] and path.lower().endswith((".eml", ".txt")),
             "draft_path")
    template = scope["message"]
    names, labels = layout["headers"], layout["sections"]
    _require(len(names) == 2 and set(names) == {"To", "Subject"} and len(labels) == len(template["sections"])
             and set(labels) == template["sections"].keys(), "draft_layout")
    currency = scope["partition"]["currency"]
    _require(bool(re.fullmatch(r"[A-Z]{3}", currency)), "currency")

    def amount(cents):
        units, fraction = divmod(cents, 100)
        return f"{units},{fraction:02d} {currency}"

    cutoff_text = cutoff.strftime("%d/%m/%Y à %H h %M")
    if cutoff.second or cutoff.microsecond:
        fraction = f",{cutoff.microsecond:06d}".rstrip("0") if cutoff.microsecond else ""
        cutoff_text += f" min {cutoff.second:02d}{fraction} s"
    subject_values = {"batch": scope["partition"]["batch"], "cutoff_utc": cutoff_text + " UTC"}
    subject = _text(_expand(template["subject"], subject_values, 240), 400).strip()
    header_values = {"To": mandate["address"], "Subject": subject}
    headers = [f"{name}: {header_values[name]}" for name in names]
    if path.lower().endswith(".eml"):
        headers.extend(_MIME)
    envelope, separator, body = text.partition("\n\n")
    _require(bool(separator) and envelope == "\n".join(headers), "draft_envelope")

    positive = [row for row in rows if row["amount"] > 0]
    lines = [_expand(template["line"], {"id": row["id"], "amount": amount(row["amount"])}, 240)
             for row in positive]
    values = {**subject_values, "recipient_name": mandate["name"],
              "proposals": "\n".join(lines) if lines else _text(template["empty"], 360),
              "total": amount(sum(row["amount"] for row in positive))}
    sections = [_text(_expand(template["sections"][label], values, 1200, multiline=True), 8000,
                      multiline=True).strip() for label in labels]
    expected_body = "\n\n".join(sections) + "\n"
    max_words = layout.get("max_words")
    _require(max_words is None or len(expected_body.split()) <= max_words, "draft_word_limit")
    _require(body == expected_body, "draft_disclosure")


def audit_settlement(scope, receipt, *, tables, csv_text, draft_text, draft_layout, draft_path, csv_columns=None):
    """Check a prepared declaration, source tables and exact output pair. Raise ValueError on divergence.

    The receipt is corroborated by the source tables. An optional csv_columns
    preserves the initial header order. Checked rows and identities are excluded
    from the return value and error messages.
    """
    try:
        cutoff = _instant(scope["cutoff"])
        mandate = _mandate(scope, tables, cutoff)
        rows, evidence = _claims(scope, tables, cutoff)
        expected = {"mandate": mandate, "fields": _FIELDS, "claims": evidence}
        _require(_identity(receipt, 524288) == _identity(expected, 524288), "receipt")
        _check_csv(scope, rows, csv_text, csv_columns)
        _check_draft(scope, rows, mandate, cutoff, draft_text, draft_layout, draft_path)
    except _AuditError:
        raise
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError, csv.Error):
        raise ValueError("invalid_audit_input") from None
