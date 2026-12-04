"""Deterministic allocation from an explicit operator-provided table mapping."""

import re
from unicodedata import category

from .records_runtime import _HELPER_ITEMS, _as_of_point, allocate_integer, latest_as_of


_SCOPE = {"records", "capacities", "cutoff", "fields", "eligible_status", "priorities", "columns", "summary"}
_RECORD_FIELDS = {"id", "revision", "known", "group", "quantity", "priority", "status"}
_CAPACITY_FIELDS = {"capacity_group", "capacity"}
_CSV_VALUES = {"id", "group", "quantity", "granted", "shortfall", "priority", "revision", "status"}
_SUMMARY_VALUES = {"cutoff", "total_granted", "conflicts", "groups"}
_UNSIGNED_INTEGER = re.compile(r"[0-9]+\Z")


def _is_text(value):
    return (isinstance(value, str) and bool(value.strip())
            and not any(category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in value))


def _text(value):
    if not _is_text(value):
        raise ValueError("Allocation identifiers, groups, priorities and statuses must be nonempty text")
    return value


def _integer(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and _UNSIGNED_INTEGER.fullmatch(value):
        try:
            return int(value)
        except ValueError:
            pass
    raise ValueError("Allocation revision, quantity and capacity must be nonnegative integers")


def _check_table(inputs, path, required):
    rows = inputs[path]
    if not isinstance(rows, (list, tuple)) or len(rows) > _HELPER_ITEMS:
        raise ValueError("Allocation inputs must be bounded tables of records")
    if any(not isinstance(row, dict) or not required <= row.keys() for row in rows):
        raise ValueError("An allocation field names a column missing from its input table")


def parse_allocation(value, inputs):
    """Validate declared input paths and check mapped columns when their tables are available."""
    if not isinstance(value, dict) or set(value) != _SCOPE:
        raise ValueError("Allocation requires records, capacities, cutoff, fields, eligible_status, priorities, columns and summary")
    records, capacities = value["records"], value["capacities"]
    if (not isinstance(inputs, (dict, list, tuple)) or not _is_text(records) or not _is_text(capacities)
            or records == capacities or records not in inputs or capacities not in inputs):
        raise ValueError("Allocation requires two distinct declared input paths")
    if not isinstance(inputs, dict) and (len(inputs) > _HELPER_ITEMS or any(not _is_text(path) for path in inputs)
                                         or len(set(inputs)) != len(inputs)):
        raise ValueError("Allocation requires a bounded list of distinct declared input paths")
    cutoff = value["cutoff"]
    _as_of_point(cutoff)

    fields = value["fields"]
    if (not isinstance(fields, dict) or set(fields) != _RECORD_FIELDS | _CAPACITY_FIELDS
            or any(not _is_text(name) for name in fields.values())):
        raise ValueError("Allocation fields must map every required role to a column name")
    if isinstance(inputs, dict):
        _check_table(inputs, records, {fields[key] for key in _RECORD_FIELDS})
        _check_table(inputs, capacities, {fields[key] for key in _CAPACITY_FIELDS})

    eligible_status, priorities = value["eligible_status"], value["priorities"]
    if (not _is_text(eligible_status) or not isinstance(priorities, list) or not 1 <= len(priorities) <= _HELPER_ITEMS
            or any(not _is_text(priority) for priority in priorities) or len(set(priorities)) != len(priorities)):
        raise ValueError("Allocation requires an eligible status and unique ordered priorities")
    columns = value["columns"]
    if (not isinstance(columns, dict) or not 1 <= len(columns) <= 64
            or any(not _is_text(name) or not isinstance(field, str) or field not in _CSV_VALUES
                   for name, field in columns.items())):
        raise ValueError("Allocation columns must map CSV headers to supported values")
    summary = value["summary"]
    if (not isinstance(summary, dict) or set(summary) != _SUMMARY_VALUES
            or any(not _is_text(name) for name in summary.values()) or len(set(summary.values())) != len(summary)):
        raise ValueError("Allocation summary must give every summary field a distinct output name")
    return {"records": records, "capacities": capacities, "cutoff": cutoff, "fields": fields.copy(),
            "eligible_status": eligible_status, "priorities": priorities.copy(), "columns": columns.copy(),
            "summary": summary.copy()}


def calculate_allocation(allocation, inputs):
    """Project exact grants and shortfalls into the declared CSV and summary fields."""
    if not isinstance(inputs, dict):
        raise ValueError("Allocation calculation requires loaded input tables")
    allocation = parse_allocation(allocation, inputs)
    fields = allocation["fields"]
    capacities = {}
    for row in inputs[allocation["capacities"]]:
        group = _text(row[fields["capacity_group"]])
        if group in capacities:
            raise ValueError("Allocation capacity groups must be unique")
        capacities[group] = _integer(row[fields["capacity"]])

    priorities = {priority: index for index, priority in enumerate(allocation["priorities"])}
    records = inputs[allocation["records"]]
    try:
        latest = latest_as_of(records, (fields["id"],), fields["known"], allocation["cutoff"],
                              lambda row: _integer(row[fields["revision"]]))
    except TypeError:
        raise ValueError("Allocation groups require scalar text identifiers and JSON records") from None

    requests, conflicts = [], []
    for (identifier,), winners in latest.items():
        identifier = _text(identifier)
        if len(winners) != 1:
            conflicts.append(identifier)
            continue
        row, = winners
        status = _text(row[fields["status"]])
        if status != allocation["eligible_status"]:
            continue
        priority = _text(row[fields["priority"]])
        if priority not in priorities:
            raise ValueError("An eligible allocation record has an unsupported priority")
        group = _text(row[fields["group"]])
        if group not in capacities:
            raise ValueError("An eligible allocation record has no declared group capacity")
        requests.append({"id": identifier, "group": group, "quantity": _integer(row[fields["quantity"]]),
                         "priority": priority, "revision": _integer(row[fields["revision"]]), "status": status})

    requests.sort(key=lambda row: (priorities[row["priority"]], row["id"]))
    grouped = {group: [] for group in sorted(capacities)}
    for row in requests:
        grouped[row["group"]].append(row)
    groups = {}
    for group, rows in grouped.items():
        quantities = [row["quantity"] for row in rows]
        grants, remainder = allocate_integer(capacities[group], quantities)
        granted = capacities[group] - remainder
        groups[group] = {"granted": granted, "shortfall": sum(quantities) - granted}
        for row, grant in zip(rows, grants, strict=True):
            row["granted"] = grant
            row["shortfall"] = row["quantity"] - grant

    summary = {"cutoff": allocation["cutoff"], "total_granted": sum(group["granted"] for group in groups.values()),
               "conflicts": sorted(conflicts), "groups": groups}
    return {"rows": [{column: row[field] for column, field in allocation["columns"].items()} for row in requests],
            "summary": {name: summary[field] for field, name in allocation["summary"].items()}}
