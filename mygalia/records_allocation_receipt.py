"""Verify declared allocations against their serialized review evidence."""

import csv
from copy import deepcopy
from io import StringIO

from .records import _csv_rows, _dump, _json
from .records_allocation import _integer, parse_allocation
from .records_plan import _input_table, _read, snapshot_records_outputs
from .records_runtime import _as_of_point
from .workspace import redact


_RECEIPT = "allocation_checks"
_GUIDANCE = (
    " Use allocation_checks as evidence for the declared calculations. "
    "Independently review how the declaration and deliverables satisfy the task and policy."
)
_CORE_FIELDS = {"id", "group", "quantity", "granted", "shortfall"}
_AMOUNTS = {"granted", "shortfall"}


def _visible_winners(scope, rows):
    """Track the largest visible numeric rank and only its distinct full rows."""
    fields = scope["fields"]
    cutoff = _as_of_point(scope["cutoff"])
    winners = {}
    for row in rows:
        known = _as_of_point(row[fields["known"]])
        if type(known) is not type(cutoff):
            raise ValueError("Incomparable cutoff keys")
        if known > cutoff:
            continue
        identifier = row[fields["id"]]
        revision = _integer(row[fields["revision"]])
        rank, choices = winners.get(identifier, (-1, {}))
        if revision > rank:
            choices = {}
        if revision >= rank:
            choices[_dump(row, sort_keys=True)] = row
            winners[identifier] = (revision, choices)
    return winners


def _verify_allocation(prepared, inputs, csv_data, json_data):
    scope = parse_allocation(prepared.allocation, inputs)
    columns = scope["columns"]
    if prepared.prefix_columns or not _CORE_FIELDS.issubset(columns.values()):
        raise ValueError("Allocation projection does not support a receipt")
    fields = scope["fields"]
    limits = {}
    for row in inputs[scope["capacities"]]:
        group = row[fields["capacity_group"]]
        if group in limits:
            raise ValueError("Repeated capacity group")
        limits[group] = _integer(row[fields["capacity"]])

    priority = {name: index for index, name in enumerate(scope["priorities"])}
    winners = _visible_winners(scope, inputs[scope["records"]])
    selected, conflicts = [], []
    for identifier, (revision, choices) in winners.items():
        if len(choices) != 1:
            conflicts.append(identifier)
            continue
        row, = choices.values()
        if row[fields["status"]] == scope["eligible_status"]:
            projected = {role: row[fields[role]] for role in ("id", "group", "status", "priority")}
            selected.append({**projected, "revision": revision, "quantity": _integer(row[fields["quantity"]])})
    selected.sort(key=lambda row: (priority[row["priority"]], row["id"]))

    text = csv_data.decode("utf-8")
    header = next(csv.reader(StringIO(text, newline=""), strict=True), ())
    actual, _ = _csv_rows(text)
    if tuple(header) != prepared.columns or len(actual) != len(selected):
        raise ValueError("Allocation CSV does not match the declared header or selected row count")
    for row, expected in zip(actual, selected, strict=True):
        if any(row[column] != str(expected[role]) for column, role in columns.items() if role not in _AMOUNTS):
            raise ValueError("Allocation CSV does not match the selected rows or priority order")

    preceding_demand = dict.fromkeys(limits, 0)
    groups = {name: {"granted": 0, "shortfall": 0} for name in limits}
    for row, expected in zip(actual, selected, strict=True):
        name, quantity = expected["group"], expected["quantity"]
        # Check each grant from the demand prefix independently of the computing engine's grants.
        grant = min(quantity, max(0, limits[name] - preceding_demand[name]))
        preceding_demand[name] += quantity
        amounts = {"granted": grant, "shortfall": quantity - grant}
        if any(row[column] != str(amounts[role]) for column, role in columns.items() if role in _AMOUNTS):
            raise ValueError("Allocation CSV does not match the per-row grants and shortfalls")
        groups[name]["granted"] += grant
        groups[name]["shortfall"] += quantity - grant

    summary = {"cutoff": scope["cutoff"], "conflicts": sorted(conflicts), "groups": groups,
               "total_granted": sum(group["granted"] for group in groups.values())}
    expected_summary = {name: summary[role] for role, name in scope["summary"].items()}
    if _dump(expected_summary, sort_keys=True) != _dump(_json(json_data.decode("utf-8")), sort_keys=True):
        raise ValueError("Allocation JSON does not reconcile with the checked CSV and declared capacities")

    used_groups = {row["group"] for row in selected}
    return {
        "visible_ids": len(winners), "eligible_rows": len(selected), "conflicts": len(conflicts),
        "excluded_status": len(winners) - len(selected) - len(conflicts),
        "capacity_groups": len(limits), "empty_groups": len(limits.keys() - used_groups),
        "checked": ["latest_visible_output_and_priority_order", "row_grants_and_shortfalls",
                    "group_and_total_reconciliation"],
    }


def fit_allocation_receipt(workspace, prepared, verified_manifest, system, prompt, input_bytes, *, masker=None):
    """Augment only a complete first review of an independently verified allocation.

    Callers must establish the oracle verdict and first-review status. None leaves the original
    packet and its normal review in place. The receipt contains only checks and aggregate counts.
    """
    scope = prepared.allocation
    available = input_bytes - len((system + _GUIDANCE).encode())
    if scope is None or available <= 0 or len(prompt.encode()) > available:
        return None
    required = {scope["records"], scope["capacities"]}
    authorized = set(prepared.review_inputs)
    if not required <= authorized:
        return None
    try:
        packet = _json(prompt)
        if not isinstance(packet, dict):
            return None
        declaration = packet.get("operator_scope")
        paths = packet.get("input_files")
        output_paths = {prepared.csv_path, prepared.companion_path}
        policies = prepared.fingerprints.keys() - prepared.inputs.keys() - output_paths
        if (not isinstance(declaration, dict) or declaration.get("allocation") != scope
                or not isinstance(paths, list) or not all(isinstance(path, str) for path in paths)
                or len(paths) != len(set(paths))
                or not (required | policies) <= set(paths) <= (authorized | policies)
                or packet.get("patch", "") != "" or type(packet.get("uncovered_files")) is not int
                or packet["uncovered_files"] != 0 or _RECEIPT in packet
                or not isinstance(packet.get("previous_outputs"), dict)
                or packet["previous_outputs"].keys() != output_paths):
            return None

        outputs = snapshot_records_outputs(workspace, prepared, verified_manifest)
        sources = {}
        for path in paths:
            image = _read(workspace, path, available)
            if image.fingerprint != prepared.fingerprints[path] or image.fingerprint[0] != verified_manifest.get(path):
                return None
            sources[path] = image
        complete_files = {**sources, **outputs}
        complete = "\n\n".join(f"{path}\n{image.data.decode('utf-8')}" for path, image in sorted(complete_files.items()))
        if packet.get("small_files") != complete:
            return None
        tables = {path: _input_table(workspace, path, sources[path])[0] for path in required}
        packet[_RECEIPT] = _verify_allocation(prepared, tables, outputs[prepared.csv_path].data,
                                             outputs[prepared.companion_path].data)
        augmented = _dump(packet)
        if len(augmented.encode()) > available or redact(augmented, workspace.root) != augmented:
            return None
        if masker is not None and deepcopy(masker).mask(packet) != packet:
            return None
        if workspace.snapshot() != verified_manifest:
            return None
    except (OSError, ValueError, TypeError, KeyError, csv.Error):
        return None
    return system + _GUIDANCE, augmented
