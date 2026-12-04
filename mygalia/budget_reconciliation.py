"""Deterministic budget closing from declared input columns and workbook targets."""

from datetime import date
from itertools import groupby
import re

from .formulas import _sheet_name
from .records_runtime import _HELPER_ITEMS, latest_as_of, unique
from .xlsx import _address, _BATCH_CELLS, _coordinates


def _text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        raise ValueError("Budget identifiers, states and labels require bounded text")
    try:
        if len(value.encode()) <= 4096:
            return value
    except UnicodeError:
        pass
    raise ValueError("Budget identifiers, states and labels require bounded text")


def _integer(value):
    if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]{1,15}", value):
        value = int(value)
    if type(value) is not int or abs(value) >= 10**15:
        raise ValueError("Budget revisions and cent amounts require exact Excel-range integers")
    return value


def _date(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            date.fromisoformat(value)
            return value
        except ValueError:
            pass
    raise ValueError("Budget dates require valid ISO calendar dates")


def _month(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}", value) is None:
        raise ValueError("Budget months require ISO year and month")
    _date(value + "-01")
    return value


_MOVEMENT = {"reference": _text, "revision": _integer, "captured": _date, "month": _month,
             "service": _text, "account": _text, "status": _text, "amount": _integer}
_PARAMETERS = {"month": _month, "cutoff": _date, "charge_status": _text, "credit_status": _text}
_ENVELOPE = {"service": _text, "account": _text, "cap": _integer}


def _table(inputs, declaration, fields):
    rows = inputs.get(declaration["table"])
    if not isinstance(rows, (list, tuple)) or len(rows) > _HELPER_ITEMS:
        raise ValueError("Budget reconciliation requires bounded declared input tables")
    columns = declaration["columns"]
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Budget input rows must be objects")
        try:
            projected = {name: convert(row[columns[name]]) for name, convert in fields.items()}
        except KeyError:
            raise ValueError("A declared budget column is missing from an input row") from None
        yield row, projected


def _sheet_prefix(name):
    _sheet_name(name)
    if re.fullmatch(r"[^\W\d][\w.]*", name):
        return name + "!"
    return "'" + name.replace("'", "''") + "'!"


def _sum_rows(prefix, column, rows):
    ranges = []
    for _, run in groupby(enumerate(rows), key=lambda item: item[1] - item[0]):
        block = [row for _, row in run]
        first = _address(block[0], column)
        suffix = ":" + _address(block[-1], column) if len(block) > 1 else ""
        ranges.append(prefix + first + suffix)
    return {"formula": "SUM(" + ",".join(ranges) + ")"}


def budget_reconciliation(inputs, spec):
    """Return scoped XLSX row groups for a validated reconciliation declaration."""
    if not isinstance(inputs, dict) or not isinstance(spec, dict):
        raise ValueError("Budget reconciliation requires table and declaration objects")
    parameters = [row for _, row in _table(inputs, spec["parameters"], _PARAMETERS)]
    if len(parameters) != 1:
        raise ValueError("Budget reconciliation needs exactly one parameter row")
    options = parameters[0]
    money_statuses = (options["charge_status"], options["credit_status"])
    if money_statuses[0] == money_statuses[1]:
        raise ValueError("Budget charge and credit states must differ")

    canonical = []
    for source in spec["sources"]:
        for _, row in _table(inputs, source, _MOVEMENT):
            if len(canonical) == _HELPER_ITEMS:
                raise ValueError("Budget movements exceed the row limit")
            canonical.append(row)
    records = unique(canonical)
    late = sum(row["captured"] > options["cutoff"] for row in records)
    versions = latest_as_of(records, ("reference",), "captured", options["cutoff"], lambda row: row["revision"])

    declared_envelopes = spec["envelopes"]
    _, locator, envelope_sheet = declared_envelopes["table"].rpartition("::")
    cap_column = declared_envelopes["columns"]["cap"]
    if not locator or not isinstance(cap_column, str) or re.fullmatch(r"[A-Za-z]{1,3}", cap_column) is None:
        raise ValueError("Budget envelopes require a worksheet and column reference")
    envelope_prefix = _sheet_prefix(envelope_sheet)
    _, cap_index = _coordinates(cap_column + "1")
    envelopes = {}
    physical_rows = set()
    for original, row in _table(inputs, declared_envelopes, _ENVELOPE):
        physical_row = original.get("_row")
        pair = row["service"], row["account"]
        if (type(physical_row) is not int or physical_row < 1 or physical_row in physical_rows
                or pair in envelopes):
            raise ValueError("Budget envelopes require unique physical rows and service-account pairs")
        physical_rows.add(physical_row)
        cap_address = _address(physical_row, cap_index)
        _coordinates(cap_address)
        envelopes[pair] = cap_address
    if not envelopes:
        raise ValueError("Budget reconciliation requires at least one envelope")
    service_count = len({service for service, _ in envelopes})
    if 5 * len(envelopes) + 2 * (service_count + 1) + 3 > _BATCH_CELLS:
        raise ValueError("Budget reconciliation exceeds the workbook cell limit")

    sums = {pair: [0, 0] for pair in envelopes}
    conflicts = outside = 0
    for winners in versions.values():
        if len(winners) != 1:
            conflicts += 1
            continue
        row = winners[0]
        if row["month"] != options["month"] or row["status"] not in money_statuses:
            continue
        pair = row["service"], row["account"]
        if pair not in sums:
            outside += 1
            continue
        sums[pair][money_statuses.index(row["status"])] += row["amount"]

    detail, summary = spec["detail"], spec["summary"]
    detail_prefix = _sheet_prefix(detail["sheet"])
    _sheet_name(summary["sheet"])
    first_detail, detail_column = _coordinates(detail["start"])
    first_summary, summary_column = _coordinates(summary["start"])
    first_diagnostic, diagnostic_column = _coordinates(summary["diagnostics"])
    _coordinates(_address(first_detail + len(envelopes) - 1, detail_column + 4))
    _coordinates(_address(first_diagnostic + 2, diagnostic_column))
    over = _text(spec["labels"]["over"]).replace('"', '""')
    ok = _text(spec["labels"]["ok"]).replace('"', '""')

    detail_rows, services = [], {}
    for physical_row, (pair, cap_address) in enumerate(envelopes.items(), first_detail):
        services.setdefault(pair[0], []).append(physical_row)
        charge, credit, net, balance = (_address(physical_row, detail_column + offset) for offset in range(4))
        detail_rows.append([*(_integer(amount) for amount in sums[pair]),
                            {"formula": f"{charge}+{credit}"}, {"formula": f"{envelope_prefix}{cap_address}-{net}"},
                            {"formula": f'IF({balance}<0,"{over}","{ok}")'}])

    total_row = first_summary + len(services)
    _coordinates(_address(total_row, summary_column + 1))
    summary_rows = [[_sum_rows(detail_prefix, detail_column + offset, rows) for offset in (2, 3)]
                    for rows in services.values()]
    summary_rows.append([_sum_rows("", summary_column + offset, range(first_summary, total_row)) for offset in (0, 1)])
    return {"groups": [
        {"sheet": detail["sheet"], "start": detail["start"], "rows": detail_rows},
        {"sheet": summary["sheet"], "start": summary["start"], "rows": summary_rows},
        {"sheet": summary["sheet"], "start": summary["diagnostics"], "rows": [[conflicts], [outside], [late]]},
    ]}
