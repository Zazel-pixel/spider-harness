"""Deterministic point-in-time payout with an explicit table and output mapping."""

from bisect import bisect_right
from collections import defaultdict
import re

from .records_allocation import _is_text
from .records_runtime import _HELPER_ITEMS, _as_of_point, latest_as_of, round_ratio


_TABLES = {
    "items": ("item_fields", {"id", "category", "currency", "effective"}),
    "terms": ("term_fields", {"category", "currency", "effective", "known", "revision", "deductible", "share", "cap"}),
    "changes": ("change_fields", {"id", "key", "known", "revision", "state", "value"}),
}
_MAPS = {
    "statuses": {"calculated", "review"},
    "reasons": {"calculated", "missing_term", "term_conflict", "change_conflict"},
    "summary": {"cutoff", "calculated", "review", "review_ids", "groups"},
    "group_fields": {"calculated", "review", "amount", "result"},
}
_NUMERIC_FIELDS = ("revision", "amount", "deductible", "share", "cap", "result")
_CSV_VALUES = {"id", "currency", "status", "reason", *_NUMERIC_FIELDS}
_SCOPE = {*_TABLES, *(field for field, _ in _TABLES.values()), *_MAPS,
          "cutoff", "included_state", "share_denominator", "columns"}
_UNSIGNED = re.compile(r"[0-9]+\Z")
_SIGNED = re.compile(r"[+-]?[0-9]+\Z")


def _text(value):
    if not _is_text(value):
        raise ValueError("Payout identifiers, categories, currencies and states must be nonempty text")
    return value


def _integer(value, *, signed=False):
    if type(value) is int and (signed or value >= 0):
        return value
    pattern = _SIGNED if signed else _UNSIGNED
    if isinstance(value, str) and pattern.fullmatch(value):
        try:
            return int(value)
        except ValueError:
            pass
    if signed:
        raise ValueError("Payout change amounts must be signed integers")
    raise ValueError("Payout revisions and terms must be nonnegative integers")


def _mapping(value, fields, label, *, distinct=False):
    if (not isinstance(value, dict) or set(value) != fields
            or any(not _is_text(name) for name in value.values())):
        raise ValueError(f"Payout {label} must map every required role to nonempty text")
    if distinct and len(set(value.values())) != len(value):
        raise ValueError(f"Payout {label} must use distinct output values")
    return value.copy()


def parse_payout(value, inputs):
    """Validate the operator mapping and check table shape when data is available."""
    if not isinstance(value, dict) or set(value) != _SCOPE:
        raise ValueError("Payout requires items, terms, changes, cutoff and complete calculation and output mappings")
    paths = [value[table] for table in _TABLES]
    if (not isinstance(inputs, (dict, list, tuple)) or any(not _is_text(path) or path not in inputs for path in paths)
            or len(set(paths)) != len(paths)):
        raise ValueError("Payout requires three distinct declared input paths")
    if not isinstance(inputs, dict) and (len(inputs) > _HELPER_ITEMS or any(not _is_text(path) for path in inputs)
                                         or len(set(inputs)) != len(inputs)):
        raise ValueError("Payout requires a bounded list of distinct declared input paths")

    cutoff = value["cutoff"]
    _as_of_point(cutoff)
    denominator = value["share_denominator"]
    if type(denominator) is not int or denominator < 1:
        raise ValueError("Payout share_denominator must be a positive integer")
    if not _is_text(value["included_state"]):
        raise ValueError("Payout included_state must be nonempty text")
    columns = value["columns"]
    if (not isinstance(columns, dict) or not 1 <= len(columns) <= 64
            or any(not _is_text(name) or not isinstance(field, str) or field not in _CSV_VALUES
                   for name, field in columns.items())):
        raise ValueError("Payout columns must map CSV headers to supported values")

    result = {**value, "columns": columns.copy()}
    for table, (label, fields) in _TABLES.items():
        mapping = _mapping(value[label], fields, label)
        if isinstance(inputs, dict):
            rows = inputs[value[table]]
            if not isinstance(rows, (list, tuple)) or len(rows) > _HELPER_ITEMS:
                raise ValueError("Payout inputs must be bounded tables of records")
            required = set(mapping.values())
            if any(not isinstance(row, dict) or not required <= row.keys() for row in rows):
                raise ValueError(f"A payout {label} role names a column missing from its input table")
        result[label] = mapping
    for label, fields in _MAPS.items():
        result[label] = _mapping(value[label], fields, label, distinct=True)
    return result


def _terms_by_effective(rows, fields, cutoff):
    boundary = _as_of_point(cutoff)
    buckets = defaultdict(dict)
    for row in rows:
        known = _as_of_point(row[fields["known"]])
        if type(known) is not type(boundary):
            raise ValueError("Payout known times and cutoff must use the same type")
        if known > boundary:
            continue
        pair = (_text(row[fields["category"]]), _text(row[fields["currency"]]))
        effective = _as_of_point(row[fields["effective"]])
        buckets[pair].setdefault(effective, []).append(row)
    try:
        return {key: (sorted(by_date), by_date) for key, by_date in buckets.items()}
    except TypeError:
        raise ValueError("Payout effective times must use the same type for each category and currency") from None


def _term_winners(index, cache, pair, effective, fields, cutoff):
    if pair not in index:
        return []
    dates, buckets = index[pair]
    if type(dates[0]) is not type(effective):
        raise ValueError("Payout item and term effective times must use the same type")
    position = bisect_right(dates, effective)
    if not position:
        return []
    selected_date = dates[position - 1]
    key = (*pair, selected_date)
    if key not in cache:
        # Rank only the chosen effective date. The helper also keeps distinct full-row ties.
        cache[key] = latest_as_of(buckets[selected_date], (fields["category"], fields["currency"]),
                                  fields["known"], cutoff, lambda row: _integer(row[fields["revision"]]))[pair]
    return cache[key]


def _changes_by_item(rows, fields, cutoff):
    try:
        winners = latest_as_of(rows, (fields["id"], fields["key"]), fields["known"], cutoff,
                               lambda row: _integer(row[fields["revision"]]))
    except TypeError:
        raise ValueError("Payout changes require text identities and JSON records") from None
    by_item, conflicts = defaultdict(list), set()
    for (identifier, key), choices in winners.items():
        identifier = _text(identifier)
        _text(key)
        if len(choices) > 1:
            conflicts.add(identifier)
        else:
            by_item[identifier].append(choices[0])
    return by_item, conflicts


def _amounts(term, changes, scope):
    terms, fields = scope["term_fields"], scope["change_fields"]
    values = {name: _integer(term[terms[name]]) for name in ("revision", "deductible", "share", "cap")}
    amount = max(0, sum(_integer(row[fields["value"]], signed=True) for row in changes
                        if _text(row[fields["state"]]) == scope["included_state"]))
    eligible = max(0, amount - values["deductible"])
    result = min(values["cap"], round_ratio(eligible * values["share"], scope["share_denominator"]))
    return {**values, "amount": amount, "result": result}


def calculate_payout(value, inputs):
    """Calculate immutable proposal and summary records using only the supplied tables."""
    if not isinstance(inputs, dict):
        raise ValueError("Payout calculation requires loaded input tables")
    scope = parse_payout(value, inputs)
    items, terms, changes = scope["item_fields"], scope["term_fields"], scope["change_fields"]
    registry = {}
    for row in inputs[scope["items"]]:
        identifier = _text(row[items["id"]])
        if identifier in registry:
            raise ValueError("Payout item identifiers must be unique")
        registry[identifier] = row

    cutoff = scope["cutoff"]
    term_index = _terms_by_effective(inputs[scope["terms"]], terms, cutoff)
    term_cache = {}
    by_item, conflicts = _changes_by_item(inputs[scope["changes"]], changes, cutoff)
    rows, review_ids = [], []
    groups = defaultdict(lambda: {"calculated": 0, "review": 0, "amount": 0, "result": 0})
    for identifier, item in sorted(registry.items()):
        category, currency = _text(item[items["category"]]), _text(item[items["currency"]])
        effective = _as_of_point(item[items["effective"]])
        winners = _term_winners(term_index, term_cache, (category, currency), effective, terms, cutoff)
        group = groups[currency]
        if not winners:
            reason = "missing_term"
        elif len(winners) > 1:
            reason = "term_conflict"
        elif identifier in conflicts:
            reason = "change_conflict"
        else:
            reason = "calculated"
        if reason == "calculated":
            numbers = _amounts(winners[0], by_item.get(identifier, ()), scope)
            group["calculated"] += 1
            group["amount"] += numbers["amount"]
            group["result"] += numbers["result"]
            status = scope["statuses"]["calculated"]
        else:
            numbers = dict.fromkeys(_NUMERIC_FIELDS)
            group["review"] += 1
            review_ids.append(identifier)
            status = scope["statuses"]["review"]
        row = {"id": identifier, "currency": currency, "status": status, "reason": scope["reasons"][reason], **numbers}
        rows.append({column: row[field] for column, field in scope["columns"].items()})

    grouped = {currency: {name: sums[field] for field, name in scope["group_fields"].items()}
               for currency, sums in sorted(groups.items())}
    summary = {"cutoff": cutoff, "calculated": len(rows) - len(review_ids), "review": len(review_ids),
               "review_ids": review_ids, "groups": grouped}
    return {"rows": rows, "summary": {name: summary[field] for field, name in scope["summary"].items()}}
