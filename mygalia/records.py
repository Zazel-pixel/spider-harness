"""Read-only, explicit chronology for bounded CSV and flat JSON records."""

import csv
from dataclasses import dataclass
from datetime import date, datetime, timezone
from io import StringIO
import json
import operator
import os
import re
import stat


_INPUT_BYTES = 64 * 1024
_QUERY_BYTES = 8 * 1024
_OUTPUT_BYTES = 8 * 1024
_RECORDS = 512
_COLUMNS = 64
_TYPES = {"int", "date", "timestamp", "text"}
_OPERATIONS = {
    "eq": operator.eq, "ne": operator.ne, "lt": operator.lt, "le": operator.le,
    "gt": operator.gt, "ge": operator.ge,
}
_DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
_TIMESTAMP = re.compile(_DATE + r"T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])\Z")
_INTEGER = re.compile(r"[+-]?[0-9]{1,19}\Z")


@dataclass(frozen=True)
class _DecimalLiteral:
    """Keep the original numeric lexeme between JSON read and write."""

    source: str


def _unique(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError("Duplicate JSON field")
        record[key] = value
    return record


def _nonfinite(_):
    raise ValueError("JSON numbers must be finite")


def _json(text):
    try:
        return json.loads(text, object_pairs_hook=_unique, parse_float=_DecimalLiteral, parse_constant=_nonfinite)
    except RecursionError as error:
        raise ValueError("JSON is nested too deeply") from error


def _dump(value, *, sort_keys=False):
    if isinstance(value, _DecimalLiteral):
        return value.source
    if isinstance(value, dict):
        keys = sorted(value) if sort_keys else value
        fields = (_dump(key) + ":" + _dump(value[key], sort_keys=sort_keys) for key in keys)
        return "{" + ",".join(fields) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_dump(item, sort_keys=sort_keys) for item in value) + "]"
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def parse_query(text):
    if not isinstance(text, str) or len(text.encode()) > _QUERY_BYTES:
        raise ValueError("Record query must be JSON of at most 8 KiB")
    return _json(text)


def _column(value):
    if not isinstance(value, str) or not value or len(value.encode()) > 128:
        raise ValueError("Expected a non-empty column name of at most 128 UTF-8 bytes")
    return value


def _names(values, limit):
    if not isinstance(values, list) or not 1 <= len(values) <= limit:
        raise ValueError(f"Supply between 1 and {limit} column names")
    names = [_column(value) for value in values]
    if len(set(names)) != len(names):
        raise ValueError("Column names must be distinct")
    return names


def _type(value):
    if not isinstance(value, str) or value not in _TYPES:
        raise ValueError("Record types are int, date, timestamp and text")
    return value


def _sort_fields(values, *, required):
    if not isinstance(values, list) or not int(required) <= len(values) <= 4:
        raise ValueError("Rank and min accept at most four typed columns, rank requires at least one")
    if any(not isinstance(item, list) or len(item) != 2 for item in values):
        raise ValueError("Typed column entries must be [column, type]")
    if values:
        _names([item[0] for item in values], 4)
    return [(column, _type(kind)) for column, kind in values]


def _coerce(value, kind, column):
    try:
        if kind == "text" and isinstance(value, str):
            return value
        if kind == "int":
            if isinstance(value, str) and _INTEGER.fullmatch(value):
                value = int(value)
            if type(value) is int and -(2**63) <= value < 2**63:
                return value
        if kind == "date" and isinstance(value, str) and re.fullmatch(_DATE, value):
            return date.fromisoformat(value)
        if kind == "timestamp" and isinstance(value, str) and _TIMESTAMP.fullmatch(value):
            stamp = value[:-1] + "+00:00" if value.endswith("Z") else value
            return datetime.fromisoformat(stamp).astimezone(timezone.utc)
    except (ValueError, OverflowError) as error:
        raise ValueError(f"Invalid {kind} value in {column}") from error
    raise ValueError(f"Invalid {kind} value in {column}")


def _public(value):
    if isinstance(value, datetime):
        return value.isoformat().removesuffix("+00:00") + "Z"
    if isinstance(value, date):
        return value.isoformat()
    return value


def _filters(values):
    if not isinstance(values, list) or len(values) > 8:
        raise ValueError("Supply at most eight prefilters")
    result = []
    for entry in values:
        if not isinstance(entry, list) or len(entry) != 4:
            raise ValueError("Prefilter entries must be [column, op, type, value]")
        column, op, kind, value = entry
        column, kind = _column(column), _type(kind)
        if not isinstance(op, str) or op not in _OPERATIONS:
            raise ValueError("Prefilter operators are eq, ne, lt, le, gt and ge")
        result.append((column, _OPERATIONS[op], kind, _coerce(value, kind, column)))
    return result


def _csv_rows(text, *, delimiter=","):
    try:
        reader = csv.reader(StringIO(text, newline=""), delimiter=delimiter, strict=True)
        names = _names(next(reader, []), _COLUMNS)
        rows = []
        for values in reader:
            if len(rows) == _RECORDS:
                raise ValueError("Record input exceeds 512 rows")
            if len(values) != len(names):
                raise ValueError("CSV records must match their header width")
            rows.append(dict(zip(names, values, strict=True)))
    except csv.Error as error:
        raise ValueError("Invalid CSV record input") from error
    return rows, set(names)


def _scalar(value):
    return value is None or isinstance(value, (str, bool, int, _DecimalLiteral))


def _json_rows(text):
    rows = _json(text)
    if not isinstance(rows, list) or len(rows) > _RECORDS:
        raise ValueError("JSON input must be an array of at most 512 record objects")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("JSON record input requires objects")
        _names(list(row), _COLUMNS)
        if any(not _scalar(value) and not (isinstance(value, list) and len(value) <= _COLUMNS
                                          and all(_scalar(item) for item in value)) for value in row.values()):
            raise ValueError("JSON record fields must be scalars or short arrays of scalars")
    return rows, None


def _read(workspace, path):
    target = workspace.path(path)
    kind = target.suffix.lower()
    if kind not in {".csv", ".json"}:
        raise ValueError("Select an existing .csv or .json file")
    with os.fdopen(os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        status = os.fstat(handle.fileno())
        if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
            raise ValueError("Record input must be a regular file with one hard link")
        if status.st_size > _INPUT_BYTES:
            raise ValueError("Record input exceeds 64 KiB")
        raw = handle.read(_INPUT_BYTES + 1)
        if len(raw) > _INPUT_BYTES:
            raise ValueError("Record input exceeds 64 KiB")
    return (_csv_rows if kind == ".csv" else _json_rows)(raw.decode("utf-8-sig"))


def _group_key(record, fields):
    values = tuple(record[column] for column in fields)
    if any(not (isinstance(value, str) and value or type(value) is int) for value in values):
        raise ValueError("Group keys must be non-empty text or integers")
    return values


def _group_order(values):
    return tuple((0, value) if isinstance(value, str) else (1, value) for value in values)


def _summarize(key, entries, rank_fields, min_fields):
    ranked = [(tuple(_coerce(record[column], kind, column) for column, kind in rank_fields), index, record)
              for index, record in entries]
    best = max(item[0] for item in ranked)
    alternatives = {}
    for rank, index, record in ranked:
        if rank == best:
            identity = _dump(record, sort_keys=True)
            winner = alternatives.setdefault(identity, {"source_rows": [], "values": record})
            winner["source_rows"].append(index)
    minima = {column: _public(min(_coerce(row[column], kind, column) for _, row in entries))
              for column, kind in min_fields}
    return {"key": list(key), "rank": [_public(value) for value in best],
            "min": minima, "winners": list(alternatives.values())}


def select_records(workspace, path, query):
    """Apply typed prefilters before a descending lexicographic rank per group.

    The page always includes whole groups. Source rows are 1-based data-record indices.
    """
    allowed = {"group_by", "rank", "pre", "min", "offset", "limit"}
    if not isinstance(query, dict) or set(query) - allowed or not {"group_by", "rank"} <= query.keys():
        raise ValueError("Record query requires group_by and rank")
    grouping = _names(query["group_by"], 4)
    ranking = _sort_fields(query["rank"], required=True)
    minima = _sort_fields(query.get("min", []), required=False)
    filters = _filters(query.get("pre", []))
    offset, limit = query.get("offset", 0), query.get("limit", 50)
    if type(offset) is not int or type(limit) is not int or not 0 <= offset <= _RECORDS or not 1 <= limit <= _RECORDS:
        raise ValueError("Record page offset is 0–512 and limit is 1–512 groups")
    rows, header = _read(workspace, path)
    required = {*grouping, *(column for column, _ in ranking + minima), *(entry[0] for entry in filters)}
    if header is not None and not required <= header:
        raise ValueError("A requested column is absent from the CSV header")
    entries = list(enumerate(rows, 1))
    for index, row in entries:
        if not required <= row.keys():
            raise ValueError(f"A requested column is absent from record {index}")
    counts = [len(entries)]
    for column, operation, kind, value in filters:
        entries = [(index, row) for index, row in entries if operation(_coerce(row[column], kind, column), value)]
        counts.append(len(entries))
    grouped = {}
    for index, row in entries:
        key = _group_key(row, grouping)
        grouped.setdefault(key, []).append((index, row))
    keys = sorted(grouped, key=_group_order)
    groups = [_summarize(key, grouped[key], ranking, minima) for key in keys]
    report = {"rows_after_pre": counts, "groups_total": len(groups), "groups": [], "next_offset": None}
    for position in range(offset, min(offset + limit, len(groups))):
        report["groups"].append(groups[position])
        report["next_offset"] = position + 1 if position + 1 < len(groups) else None
        if len(_dump(report).encode()) > _OUTPUT_BYTES:
            report["groups"].pop()
            if not report["groups"]:
                raise ValueError("A record group exceeds the 8 KiB output budget")
            report["next_offset"] = position
            break
    return report
