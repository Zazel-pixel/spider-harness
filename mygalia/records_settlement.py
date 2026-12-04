"""Calculate one approved-proposal register and its unsent draft from declared tables."""

from collections import defaultdict
from datetime import datetime, timezone
from email.errors import HeaderParseError
from email.headerregistry import Address
import re
from string import Formatter
from unicodedata import category

from .records_runtime import _as_of_point, allocate_integer, latest_as_of


_TABLES = {
    "claims": ({"tenant", "currency", "id", "rev", "known", "state", "priority", "amount"}, {"eligible", "withdrawn"}),
    "proofs": ({"tenant", "currency", "id", "piece", "known", "state", "amount"}, {"validated"}),
    "recipient": ({"tenant", "batch", "rev", "known", "state", "name", "address"}, {"authorized"}),
}
_SCOPE = {"partition", "cutoff", "budget", "priorities", "columns", "outcomes", "message", *_TABLES}
_OUTCOMES = {"conflict", "withdrawn", "missing", "full", "proof_cap", "envelope_cap", "exhausted"}
_OUTPUT_FIELDS = {"id", "revision", "status", "amount", "reason"}
_MESSAGE_FIELDS = {"batch", "cutoff_utc", "recipient_name", "proposals", "total"}
_CONTROL_CATEGORIES = {"Cc", "Cf", "Cs", "Zl", "Zp"}
_CURRENCY = re.compile(r"[A-Z]{3}\Z")
_INTEGER = re.compile(r"[0-9]{1,13}\Z")
_MAX_INTEGER = 10**12
_MAX_ROWS = 512
_MAX_OUTPUT_BYTES = 8000


def _text(value, label, *, maximum=160, multiline=False):
    if (not isinstance(value, str) or not value.strip() or len(value) > maximum
            or any(category(char) in _CONTROL_CATEGORIES and not (multiline and char == "\n") for char in value)
            or len(value.encode()) > maximum):
        raise ValueError(f"Settlement {label} requires bounded text")
    return value


def _integer(value, *, positive=False):
    if isinstance(value, str) and _INTEGER.fullmatch(value):
        value = int(value)
    if type(value) is not int or not int(positive) <= value <= _MAX_INTEGER:
        raise ValueError("Settlement values require bounded integer cents or revision numbers")
    return value


def _mapping(value, fields, label):
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError(f"Settlement {label} requires its declared fields")
    return {key: _text(item, label) for key, item in value.items()}


def _table(contract, role, inputs):
    fields, states = _TABLES[role]
    if not isinstance(contract, dict) or set(contract) != {"table", "columns", *states}:
        raise ValueError(f"Settlement {role} requires a table, column mapping and state labels")
    path = _text(contract["table"], "table path", maximum=400)
    if path not in inputs:
        raise ValueError("Settlement tables must use declared input paths")
    columns = _mapping(contract["columns"], fields, "columns")
    required = set(columns.values())
    if len(required) != len(columns):
        raise ValueError("Settlement column mappings must use distinct source columns")
    if isinstance(inputs, dict):
        rows = inputs[path]
        if (not isinstance(rows, (list, tuple)) or len(rows) > _MAX_ROWS
                or any(not isinstance(row, dict) or not required <= row.keys() for row in rows)):
            raise ValueError("Settlement inputs must be bounded named tables with all declared columns")
    labels = {state: _text(contract[state], "state") for state in states}
    if len(set(labels.values())) != len(labels):
        raise ValueError("Settlement state labels must be distinct")
    return {"table": path, "columns": columns, **labels}


def _template(value, allowed, *, label, multiline=False, maximum=1200):
    _text(value, label, maximum=maximum, multiline=multiline)
    fields = []
    try:
        for _, name, fmt, conversion in Formatter().parse(value):
            if name is None:
                continue
            if name not in allowed or fmt or conversion:
                raise ValueError
            fields.append(name)
    except ValueError:
        raise ValueError("Settlement templates can reference only their declared simple fields") from None
    return fields


def _message(value):
    if not isinstance(value, dict) or set(value) != {"subject", "sections", "line", "empty"}:
        raise ValueError("Settlement message requires subject, sections, line and empty templates")
    _template(value["subject"], {"batch", "cutoff_utc"}, label="subject", maximum=240)
    if sorted(_template(value["line"], {"id", "amount"}, label="proposal line", maximum=240)) != ["amount", "id"]:
        raise ValueError("Each settlement line must contain its reference and amount once")
    _text(value["empty"], "empty proposals", maximum=360)
    sections = value["sections"]
    if not isinstance(sections, dict) or not 1 <= len(sections) <= 16:
        raise ValueError("Settlement message requires bounded named sections")
    fields = []
    for label, template in sections.items():
        _text(label, "section label", maximum=80)
        fields.extend(_template(template, _MESSAGE_FIELDS, label="body section", multiline=True))
    if fields.count("proposals") != 1 or fields.count("total") != 1:
        raise ValueError("Settlement message must contain the positive proposals and their total once")
    return {**value, "sections": sections.copy()}


def parse_settlement(value, inputs):
    """Validate the operator contract against declared paths or loaded tables."""
    if not isinstance(value, dict) or set(value) != _SCOPE:
        raise ValueError("Settlement requires the complete proposal and distribution contract")
    if not isinstance(inputs, (dict, list, tuple)) or not 1 <= len(inputs) <= 8:
        raise ValueError("Settlement requires a bounded collection of declared inputs")
    paths = [_text(path, "input path", maximum=400) for path in inputs]
    if len(set(paths)) != len(paths):
        raise ValueError("Settlement input paths must be distinct")

    partition = _mapping(value["partition"], {"tenant", "currency", "batch"}, "partition")
    if not _CURRENCY.fullmatch(partition["currency"]):
        raise ValueError("Settlement requires one explicit currency code")
    if not isinstance(_as_of_point(value["cutoff"]), datetime):
        raise ValueError("Settlement cutoff must be an ISO datetime with an explicit time zone")
    budget = _integer(value["budget"])
    tables = {role: _table(value[role], role, inputs) for role in _TABLES}
    if len({table["table"] for table in tables.values()}) != len(tables):
        raise ValueError("Settlement requires distinct claims, proof and recipient tables")

    priorities = value["priorities"]
    if not isinstance(priorities, list) or not 1 <= len(priorities) <= 64:
        raise ValueError("Settlement requires bounded, ordered priorities")
    priorities = [_text(priority, "priority") for priority in priorities]
    if len(set(priorities)) != len(priorities):
        raise ValueError("Settlement priorities must be distinct")
    columns = value["columns"]
    if (not isinstance(columns, dict) or len(columns) != len(_OUTPUT_FIELDS)
            or any(type(role) is not str or role not in _OUTPUT_FIELDS for role in columns.values())
            or set(columns.values()) != _OUTPUT_FIELDS):
        raise ValueError("Settlement columns must map each supported output value once")
    columns = {_text(name, "output column"): role for name, role in columns.items()}
    outcomes = value["outcomes"]
    if not isinstance(outcomes, dict) or set(outcomes) != _OUTCOMES or any(
        not isinstance(pair, list) or len(pair) != 2 for pair in outcomes.values()
    ):
        raise ValueError("Settlement requires a status and reason for every outcome")
    outcomes = {kind: [_text(status, "status"), _text(reason, "reason")]
                for kind, (status, reason) in outcomes.items()}
    return {**value, **tables, "partition": partition, "budget": budget, "priorities": priorities, "columns": columns,
            "outcomes": outcomes, "message": _message(value["message"])}


def _latest(scope, inputs, table_name, keys, restrictions, *, versioned=True):
    table = scope[table_name]
    fields = table["columns"]
    # Preserve the entire row when canonicalizing copies, including unmapped source fields.
    rows = [row for row in inputs[table["table"]] if all(row[fields[key]] == val for key, val in restrictions.items())]
    rank = (lambda row: _integer(row[fields["rev"]])) if versioned else (lambda row: 0)
    try:
        return fields, latest_as_of(rows, tuple(fields[key] for key in keys), fields["known"], scope["cutoff"], rank)
    except TypeError:
        raise ValueError("Settlement keys require text and source rows require JSON values") from None


def _recipient(scope, inputs):
    partition = scope["partition"]
    restrictions = {"tenant": partition["tenant"], "batch": partition["batch"]}
    fields, winners = _latest(scope, inputs, "recipient", ("tenant", "batch"), restrictions)
    active = winners.get((partition["tenant"], partition["batch"]), [])
    if len(active) != 1 or active[0][fields["state"]] != scope["recipient"]["authorized"]:
        raise ValueError("Settlement has no unique currently authorized recipient")
    contact, = active
    raw = _text(contact[fields["address"]], "recipient address", maximum=254)
    try:
        address = Address(addr_spec=raw)
    except (ValueError, HeaderParseError):
        raise ValueError("Settlement requires exactly one bare email address") from None
    if not address.domain or address.addr_spec != raw:
        raise ValueError("Settlement requires exactly one bare email address")
    name = _text(contact[fields["name"]], "recipient name")
    authorization = {"rev": _integer(contact[fields["rev"]]), "known": contact[fields["known"]],
                     "state": scope["recipient"]["authorized"], "distinct_winners": len(active),
                     "name": name, "address": raw}
    return raw, name, authorization


def _proven_amounts(scope, inputs, partition):
    fields, evidence = _latest(scope, inputs, "proofs", ("id", "piece"), partition, versioned=False)
    totals = defaultdict(int)
    for (identifier, piece), copies in evidence.items():
        _text(identifier, "reference")
        _text(piece, "proof reference")
        if len(copies) != 1:
            raise ValueError("Settlement has conflicting copies of a proof")
        row, = copies
        state = _text(row[fields["state"]], "proof state")
        if state == scope["proofs"]["validated"]:
            totals[identifier] += _integer(row[fields["amount"]], positive=True)
    return totals


def _decisions(scope, inputs):
    partition = {key: scope["partition"][key] for key in ("tenant", "currency")}
    proven = _proven_amounts(scope, inputs, partition)
    fields, winners = _latest(scope, inputs, "claims", ("id",), partition)
    priorities = {priority: index for index, priority in enumerate(scope["priorities"])}
    decisions, queue, evidence = {}, [], {}

    def store(identifier, revision, outcome, amount=0):
        status, reason = scope["outcomes"][outcome]
        decisions[identifier] = {"id": identifier, "revision": revision, "status": status, "amount": amount,
                                 "reason": reason}

    for (identifier,), choices in winners.items():
        identifier = _text(identifier, "reference")
        row = choices[0]
        revision = _integer(row[fields["rev"]])
        effective = {"id": identifier, "rev": revision, "distinct_winners": len(choices)}
        evidence[identifier] = effective
        if len(choices) > 1:
            store(identifier, revision, "conflict")
            continue
        state = _text(row[fields["state"]], "claim state")
        effective["state"] = state
        if state == scope["claims"]["withdrawn"]:
            store(identifier, revision, "withdrawn")
            continue
        if state != scope["claims"]["eligible"]:
            raise ValueError("Settlement has an unsupported current claim state")
        if identifier not in proven:
            effective["proof_cents"] = 0
            store(identifier, revision, "missing")
            continue
        priority = _text(row[fields["priority"]], "claim priority")
        if priority not in priorities:
            raise ValueError("Settlement has an unsupported current claim priority")
        amount = _integer(row[fields["amount"]], positive=True)
        effective.update(priority=priority, demand_cents=amount, proof_cents=proven[identifier])
        queue.append((priorities[priority], identifier, revision, amount, min(amount, proven[identifier])))

    queue.sort()
    awards, _ = allocate_integer(scope["budget"], [item[-1] for item in queue])
    balance = scope["budget"]
    for (_, identifier, revision, requested, cap), amount in zip(queue, awards, strict=True):
        evidence[identifier]["balance_before_cents"] = balance
        balance -= amount
        if amount == requested:
            outcome = "full"
        elif not amount:
            outcome = "exhausted"
        else:
            outcome = "proof_cap" if amount == cap else "envelope_cap"
        store(identifier, revision, outcome, amount)
    order = sorted(decisions)
    return [decisions[identifier] for identifier in order], [evidence[identifier] for identifier in order]


def _utc_stamp(cutoff):
    point = _as_of_point(cutoff).astimezone(timezone.utc)
    instant = point.strftime("%d/%m/%Y à %H h %M")
    if point.second or point.microsecond:
        fraction = f",{point.microsecond:06d}".rstrip("0") if point.microsecond else ""
        instant += f" min {point.second:02d}{fraction} s"
    return instant + " UTC"


def _draft(scope, decisions, address, name):
    currency = scope["partition"]["currency"]

    def amount_text(amount):
        whole, fraction = divmod(amount, 100)
        return f"{whole},{fraction:02d} {currency}"

    message = scope["message"]
    positive = [row for row in decisions if row["amount"] > 0]
    lines = [message["line"].format(id=row["id"], amount=amount_text(row["amount"])) for row in positive]
    proposals = "\n".join(lines) if lines else message["empty"]
    _text(proposals, "expanded proposals", maximum=_MAX_OUTPUT_BYTES, multiline=True)
    header = {"batch": scope["partition"]["batch"], "cutoff_utc": _utc_stamp(scope["cutoff"])}
    safe_fields = {**header, "recipient_name": name, "proposals": proposals,
                   "total": amount_text(sum(row["amount"] for row in positive))}
    subject = _text(message["subject"].format_map(header), "expanded subject", maximum=400)
    sections = {label: template.format_map(safe_fields) for label, template in message["sections"].items()}
    if sum(len(_text(value, "expanded section", maximum=_MAX_OUTPUT_BYTES, multiline=True).encode())
           for value in sections.values()) > _MAX_OUTPUT_BYTES:
        raise ValueError("Settlement draft exceeds its byte limit")
    return {"headers": {"To": address, "Subject": subject}, "sections": sections}


def calculate_settlement(spec, tables, draft_layout, output_headers):
    """Return one verified-plan envelope; only the caller may render, check or write files."""
    result, _ = settlement_result(spec, tables, draft_layout, output_headers)
    return result


def settlement_result(spec, tables, draft_layout, output_headers):
    """Return the output envelope and the effective evidence used to calculate it."""
    if not isinstance(tables, dict):
        raise ValueError("Settlement calculation requires loaded tables")
    scope = parse_settlement(spec, tables)
    if (not isinstance(output_headers, (list, tuple)) or len(output_headers) != len(scope["columns"])
            or any(not isinstance(name, str) or name not in scope["columns"] for name in output_headers)
            or len(set(output_headers)) != len(output_headers)):
        raise ValueError("Settlement output column mapping differs from the CSV header")
    if not isinstance(draft_layout, dict):
        raise ValueError("Settlement calculation requires a declared draft layout")
    headers, sections = draft_layout.get("headers"), draft_layout.get("sections")
    if (not isinstance(headers, (tuple, list)) or len(headers) != 2 or not all(isinstance(name, str) for name in headers)
            or set(headers) != {"To", "Subject"} or not isinstance(sections, (tuple, list))
            or len(sections) != len(scope["message"]["sections"])
            or any(not isinstance(label, str) or label not in scope["message"]["sections"] for label in sections)
            or len(set(sections)) != len(sections)):
        raise ValueError("Settlement draft must match the declared To, Subject and exact body sections")

    address, name, authorization = _recipient(scope, tables)
    decisions, evidence = _decisions(scope, tables)
    rows = [{column: row[role] for column, role in scope["columns"].items()} for row in decisions]
    fields = ("id", "rev", "distinct_winners", "state", "priority", "demand_cents", "proof_cents",
              "balance_before_cents")
    receipt = {"mandate": authorization, "fields": fields,
               "claims": [[row.get(field) for field in fields] for row in evidence]}
    return {"rows": rows, "summary": _draft(scope, decisions, address, name)}, receipt
