"""Prepare private workbook tables and a bounded, schema-only transform prompt."""

import csv
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO, StringIO
import json
from pathlib import Path
from xml.parsers.expat import ExpatError
from zipfile import BadZipFile, ZipFile

from .records import _DecimalLiteral, _csv_rows, _json, _json_rows
from .records_plan import _has_controls, _local_value, _read, _relative
from .workspace import redact
from .xlsx import (
    _ARCHIVE_BYTES, _BATCH_CELLS, _MAX_ROW, _ROW_GROUPS, _Workbook, _address, _bounds, _cells,
    _first, _protect_ranges, _rows, _snapshot_cell, _valid_text, _validate_archive,
)


WORKBOOK_PROGRAM_FILE_LIMITS = {
    ".xlsx": _ARCHIVE_BYTES, ".csv": 64 * 1024, ".json": 64 * 1024, ".md": 8000, ".txt": 8000,
}
_SCOPE_BYTES = 8000
_TASK_BYTES = 6000
_POLICY_BYTES = 8000
_SCHEMA_BYTES = 8000
_INPUT_WIRE_BYTES = 48 * 1024
_SHEET_XML_BYTES = 2 * 1024 * 1024
_SHEET_ROWS = 512
_SHEET_COLUMNS = 64
_WORKBOOK_CELLS = 4096
_RECONCILIATION_ROLES = {
    "sources": {"reference", "revision", "captured", "month", "service", "account", "status", "amount"},
    "parameters": {"month", "cutoff", "charge_status", "credit_status"},
    "envelopes": {"service", "account", "cap"},
}


@dataclass(frozen=True)
class PreparedWorkbookProgram:
    prompt: str
    inputs: dict[str, list[dict]]
    workbook: str
    outputs: tuple[str, ...]
    targets: dict[str, tuple[tuple[int, int, int, int], ...]]
    fingerprints: dict[str, tuple[str, int]]
    reconciliation: dict | None = None


def _bounded(value, limit):
    if not isinstance(value, str) or len(value) > limit:
        return False
    try:
        return len(value.encode()) <= limit
    except UnicodeEncodeError:
        return False


def _name(value):
    if not _bounded(value, 128) or not value.strip() or _has_controls(value):
        raise ValueError("Workbook program requires nonempty, single-line schema labels")
    return value


def _path_list(values, suffixes, minimum):
    if not isinstance(values, list) or not minimum <= len(values) <= 8:
        raise ValueError("Workbook program requires bounded lists of explicit source paths")
    return [_relative(path, suffixes) for path in values]


def _target_bounds(target):
    if not isinstance(target, dict) or set(target) != {"sheet", "range"}:
        raise ValueError("Workbook program targets require a sheet and A1 range")
    sheet, address = _name(target["sheet"]), target["range"]
    if not _bounded(address, 32) or address.count(":") > 1 or address.endswith(":"):
        raise ValueError("Workbook program target must be an A1 cell or rectangle")
    return sheet, _bounds(address)


def _reconciliation_scope(value, workbook_tables, inputs, targets):
    fields = {*_RECONCILIATION_ROLES, "detail", "summary", "labels"}
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("Workbook reconciliation requires sources, parameters, envelopes, detail, summary and labels")
    all_tables = workbook_tables | set(inputs)

    def selector(item, role):
        if not isinstance(item, dict) or set(item) != {"table", "columns"}:
            raise ValueError("Workbook reconciliation table selection requires table and columns")
        table, columns = item["table"], item["columns"]
        allowed = workbook_tables if role == "envelopes" else all_tables
        if not isinstance(table, str) or table not in allowed:
            raise ValueError(f"Workbook reconciliation {role} must reference a declared {'worksheet' if role == 'envelopes' else 'table'}")
        if not isinstance(columns, dict) or set(columns) != _RECONCILIATION_ROLES[role]:
            raise ValueError(f"Workbook reconciliation {role} requires all declared column roles")
        columns = {name: _name(column) for name, column in columns.items()}
        if table in workbook_tables and "_row" in columns.values():
            raise ValueError("Workbook reconciliation column roles cannot use worksheet row metadata")
        return {"table": table, "columns": columns}

    sources = value["sources"]
    if not isinstance(sources, list) or not 1 <= len(sources) <= len(all_tables):
        raise ValueError("Workbook reconciliation requires a bounded nonempty list of sources")
    sources = [selector(item, "sources") for item in sources]
    if len({item["table"] for item in sources}) != len(sources):
        raise ValueError("Workbook reconciliation source tables must be distinct")
    parameters, envelopes = (selector(value[role], role) for role in ("parameters", "envelopes"))

    detail, summary = value["detail"], value["summary"]
    if not isinstance(detail, dict) or set(detail) != {"sheet", "start"}:
        raise ValueError("Workbook reconciliation detail requires a worksheet and start cell")
    if not isinstance(summary, dict) or set(summary) != {"sheet", "start", "diagnostics"}:
        raise ValueError("Workbook reconciliation summary requires a worksheet, start and diagnostics cell")
    occupied = set()

    def start_cell(sheet, address, width, height):
        if not isinstance(address, str) or ":" in address:
            raise ValueError("Workbook reconciliation outputs require an A1 start cell")
        sheet, (row, column, _, _) = _target_bounds({"sheet": sheet, "range": address})
        cells = {(r, c) for r in range(row, row + height) for c in range(column, column + width)}
        if not cells <= targets.get(sheet, set()):
            raise ValueError("Workbook reconciliation output start and its cells must fit declared targets")
        coordinates = {(sheet, r, c) for r, c in cells}
        if occupied & coordinates:
            raise ValueError("Workbook reconciliation output starts must not overlap")
        occupied.update(coordinates)
        return _address(row, column)

    detail = {"sheet": _name(detail["sheet"]), "start": start_cell(detail["sheet"], detail["start"], 5, 1)}
    summary = {"sheet": _name(summary["sheet"]), "start": start_cell(summary["sheet"], summary["start"], 2, 1),
               "diagnostics": start_cell(summary["sheet"], summary["diagnostics"], 1, 3)}
    labels = value["labels"]
    if not isinstance(labels, dict) or set(labels) != {"over", "ok"}:
        raise ValueError("Workbook reconciliation labels require over and ok text")
    labels = {key: _name(label) for key, label in labels.items()}
    if labels["over"] == labels["ok"]:
        raise ValueError("Workbook reconciliation output labels must be distinct")
    return {"sources": sources, "parameters": parameters, "envelopes": envelopes,
            "detail": detail, "summary": summary, "labels": labels}


def _scope(scope):
    required = {"workbook", "sheets", "inputs", "policies", "targets"}
    if (not isinstance(scope, dict) or not required <= scope.keys()
            or set(scope) - (required | {"header_rows", "reconciliation"})):
        raise ValueError("Workbook program scope requires workbook, sheets, inputs, policies and targets")
    workbook = _relative(scope["workbook"], {".xlsx"})
    inputs = _path_list(scope["inputs"], {".csv", ".json"}, 0)
    policies = _path_list(scope["policies"], {".md", ".txt"}, 1)
    if len({workbook, *inputs, *policies}) != 1 + len(inputs) + len(policies):
        raise ValueError("Workbook program file paths must be distinct")

    sheets = scope["sheets"]
    if not isinstance(sheets, list) or not 1 <= len(sheets) <= 8:
        raise ValueError("Workbook program requires one to eight worksheet names")
    sheets = [_name(sheet) for sheet in sheets]
    if len(set(sheets)) != len(sheets):
        raise ValueError("Workbook program worksheet names must be distinct")
    headers = scope.get("header_rows", {})
    if (not isinstance(headers, dict) or not headers.keys() <= set(sheets)
            or any(type(row) is not int or not 1 <= row <= _MAX_ROW for row in headers.values())):
        raise ValueError("Workbook program header_rows must declare one row per selected worksheet")

    targets = scope["targets"]
    if not isinstance(targets, list) or not 1 <= len(targets) <= _ROW_GROUPS:
        raise ValueError("Workbook program requires bounded target ranges")
    total = 0
    cells_by_sheet = {}
    normalized_targets = []
    for target in targets:
        sheet, (top, left, bottom, right) = _target_bounds(target)
        total += (bottom - top + 1) * (right - left + 1)
        if total > _BATCH_CELLS:
            raise ValueError("Workbook program targets exceed the cell batch limit")
        cells = {(row, column) for row in range(top, bottom + 1) for column in range(left, right + 1)}
        existing = cells_by_sheet.setdefault(sheet, set())
        if existing & cells:
            raise ValueError("Workbook program targets must not overlap")
        existing.update(cells)
        start, end = _address(top, left), _address(bottom, right)
        normalized_targets.append({"sheet": sheet, "range": start if start == end else f"{start}:{end}"})
    normalized = {"workbook": workbook, "sheets": sheets, "inputs": inputs, "policies": policies,
                  "targets": normalized_targets, "header_rows": headers.copy()}
    if "reconciliation" in scope:
        workbook_tables = {f"{workbook}::{sheet}" for sheet in sheets}
        normalized["reconciliation"] = _reconciliation_scope(scope["reconciliation"], workbook_tables, inputs,
                                                             cells_by_sheet)
    return normalized


def parse_workbook_program_scope(raw):
    if not _bounded(raw, _SCOPE_BYTES):
        raise ValueError("Workbook program scope must be a bounded JSON object")
    try:
        scope = _json(raw)
    except ValueError:
        raise ValueError("Workbook program scope must be valid JSON with unique keys") from None
    return _scope(scope)


def _json_kind(value):
    if value is None:
        return "blank"
    if isinstance(value, _DecimalLiteral):
        return "decimal-text"
    return {str: "text", int: "integer", bool: "boolean", list: "array"}[type(value)]


def _json_text(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _input_table(path, data):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("Workbook program tabular input must be UTF-8") from None
    if Path(path).suffix.lower() == ".csv":
        rows, _ = _csv_rows(text)
        columns = next(csv.reader(StringIO(text, newline=""), strict=True))
        return rows, {_name(name): ["text"] for name in columns}
    if text.lstrip().startswith("{"):
        text = "[" + text + "]"
    rows, _ = _json_rows(text)
    columns = {}
    for row in rows:
        for name, value in row.items():
            columns.setdefault(_name(name), set()).add(_json_kind(value))
    if len(columns) > _SHEET_COLUMNS:
        raise ValueError("Workbook program table exceeds the column limit")
    local = [{name: _local_value(value) for name, value in row.items()} for row in rows]
    return local, {name: sorted(kinds) for name, kinds in columns.items()}


def _typed_cell(value_type, text):
    if value_type in {"blank", "uncached"}:
        return None, "blank"
    if value_type == "boolean":
        return text == "true", "boolean"
    if value_type == "d":
        try:
            if len(text) == 10:
                date.fromisoformat(text)
            elif len(text) > 40 or "T" not in text:
                raise ValueError
            else:
                datetime.fromisoformat(text)
        except ValueError:
            raise ValueError("Invalid XLSX ISO date or timestamp cell") from None
        return text, "iso-date" if len(text) == 10 else "iso-datetime"
    if value_type == "number":
        try:
            if len(text) > 128:
                raise InvalidOperation
            number = Decimal(text)
        except InvalidOperation:
            raise ValueError("Invalid XLSX numeric cell") from None
        if -10**15 < number < 10**15 and number == number.to_integral_value():
            return int(number), "integer"
        return text, "decimal-text"
    _valid_text(text)
    return text, "excel-error" if value_type == "e" else "text"


def _sheet_table(data, shared, header_row, cells_left):
    rows, schema = [], {}
    for number, row in _rows(data):
        if len(rows) == _SHEET_ROWS:
            raise ValueError("Workbook program worksheet exceeds the row limit")
        record = {"_row": number}
        for column, cell in _cells(row, number):
            if cells_left == 0:
                raise ValueError("Workbook program exceeds the worksheet cell limit")
            cells_left -= 1
            letter = _address(1, column)[:-1]
            meta = schema.setdefault(letter, {"types": set()})
            if len(schema) > _SHEET_COLUMNS:
                raise ValueError("Workbook program worksheet exceeds the column limit")
            snapshot = _snapshot_cell(cell, shared)
            value, kind = _typed_cell(snapshot.value_type, snapshot.value)
            if number == header_row:
                if snapshot.formula is not None or (value is not None and kind != "text"):
                    raise ValueError("Workbook program header row can only contain literal text labels")
                if value is not None and value.strip():
                    meta["label"] = _name(value)
            else:
                meta["types"].add(kind)
                if snapshot.formula is not None:
                    key = "uncached_formula" if snapshot.value_type == "uncached" else "cached_formula"
                    meta[key] = True
            if value is not None and number != header_row:
                record[letter] = value
        if number != header_row:
            rows.append(record)
    if header_row is not None and not any("label" in meta for meta in schema.values()):
        raise ValueError("Workbook program header row must contain literal text labels")
    return rows, {letter: meta | {"types": sorted(meta["types"])} for letter, meta in schema.items()}, cells_left


def _protect(document, data, ranges):
    if _first(document.documentElement, "sheetProtection") is not None:
        raise ValueError("Workbook program cannot target a protected worksheet")
    cells = {(row, column) for top, left, bottom, right in ranges
             for row in range(top, bottom + 1) for column in range(left, right + 1)}
    _protect_ranges(document.documentElement, data, cells)


def _workbook_tables(raw, scope, targets):
    tables, schemas = {}, {}
    sheets = scope["sheets"]
    required = dict.fromkeys([*sheets, *targets])
    try:
        with ZipFile(BytesIO(raw)) as archive:
            _validate_archive(archive)
            book = _Workbook(archive)
            if not required.keys() <= book.sheets.keys():
                raise ValueError("Workbook program names a worksheet absent from the workbook")
            if len({part for _, part in book.sheets.values()}) != len(book.sheets):
                raise ValueError("Multiple worksheets reference the same XLSX archive part")
            parts = [book.sheets[name][1] for name in required]
            if book.shared_strings:
                parts.append(book.shared_strings)
            if sum(archive.getinfo(part).file_size for part in set(parts)) > _SHEET_XML_BYTES:
                raise ValueError("Workbook program worksheet XML exceeds the aggregate limit")
            shared = book.strings()
            cells_left = _WORKBOOK_CELLS
            for sheet in required:
                _, _, _, document, data = book.select(sheet)
                try:
                    if sheet in targets:
                        _protect(document, data, targets[sheet])
                    if sheet in sheets:
                        key = f"{scope['workbook']}::{sheet}"
                        header_row = scope["header_rows"].get(sheet)
                        rows, columns, cells_left = _sheet_table(data, shared, header_row, cells_left)
                        tables[key] = rows
                        schemas[key] = {"columns": columns, "header_row": header_row}
                finally:
                    document.unlink()
    except (BadZipFile, ExpatError, KeyError) as error:
        raise ValueError("Malformed workbook-program XLSX archive or XML") from error
    return tables, schemas


def _read_file(workspace, path):
    return _read(workspace, path, WORKBOOK_PROGRAM_FILE_LIMITS[Path(path).suffix.lower()])


def prepare_workbook_program(workspace, scope, task):
    """Capture complete local inputs and a schema-only prompt before any inference."""
    scope = _scope(scope)
    if not _bounded(task, _TASK_BYTES) or not task.strip() or redact(task, workspace.root) != task:
        raise ValueError("Workbook program requires a bounded nonempty task without redacted text")
    targets = {}
    for target in scope["targets"]:
        sheet, bounds = _target_bounds(target)
        targets.setdefault(sheet, []).append(bounds)
    targets = {sheet: tuple(ranges) for sheet, ranges in targets.items()}

    workbook = scope["workbook"]
    image = _read_file(workspace, workbook)
    tables, schemas = _workbook_tables(image.data, scope, targets)
    fingerprints = {workbook: image.fingerprint}
    for path in scope["inputs"]:
        if path in tables:
            raise ValueError("Workbook program table keys must be distinct")
        image = _read_file(workspace, path)
        rows, columns = _input_table(path, image.data)
        tables[path], schemas[path] = rows, {"columns": columns}
        fingerprints[path] = image.fingerprint
    reconciliation = scope.get("reconciliation")
    if reconciliation is not None:
        for item in (*reconciliation["sources"], reconciliation["parameters"], reconciliation["envelopes"]):
            if not set(item["columns"].values()) <= schemas[item["table"]]["columns"].keys():
                raise ValueError("A workbook reconciliation column is missing from its declared input table")
    try:
        empty_program = {"inputs": tables, "program": "", "result_kind": "workbook"}
        if len(_json_text(empty_program).encode()) > _INPUT_WIRE_BYTES:
            raise ValueError("Workbook program tables exceed the local wire limit")
    except UnicodeEncodeError:
        raise ValueError("Workbook program table contains invalid text") from None

    policies = {}
    for path in scope["policies"]:
        image = _read_file(workspace, path)
        try:
            text = image.data.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("Workbook program policy must be UTF-8") from None
        if not text.strip() or "\0" in text or redact(text, workspace.root) != text:
            raise ValueError("Workbook program policy is empty or contains invalid or redacted text")
        policies[path] = text
        fingerprints[path] = image.fingerprint
    policy_text = _json_text(policies)
    if len(policy_text.encode()) > _POLICY_BYTES:
        raise ValueError("Workbook program policies exceed the aggregate prompt limit")

    schema = _json_text({"tables": schemas, "workbook": workbook, "targets": scope["targets"]})
    if len(schema.encode()) > _SCHEMA_BYTES or redact(schema, workspace.root) != schema:
        raise ValueError("Workbook program schema exceeds its limit or contains redacted text")
    for table in schemas.values():
        for column, meta in table["columns"].items():
            label = meta.get("label", column) if isinstance(meta, dict) else column
            if redact(label, workspace.root) != label:
                raise ValueError("Workbook program schema contains redacted labels")
    if any(redact(path, workspace.root) != path for path in policies):
        raise ValueError("Workbook program policy path contains redacted text")
    prompt = (task + "\n\nTable schemas and allowed workbook targets:\n" + schema
              + "\n\nThe local inputs dict contains the complete named tables. XLSX keys are workbook path "
                "followed by :: and the worksheet name. Each XLSX record uses _row (original row number) "
                "and Excel column letters. The declared header_row is metadata and is already omitted from inputs. "
                "Use all remaining input rows. Missing keys mean blank. "
                "Formula cells supply their stored results only. Native dates and timestamps are ISO strings. "
                "Numeric cells with date display formats stay numeric. Decimal-text is exact; use Decimal to compute. "
                "CSV values are strings and a standalone JSON object becomes a one-row table. "
                'Set result={"groups":[{"sheet":"Sheet","start":"A2","rows":[[1,{"formula":"A2+1"}]]}]}. '
                "Use only allowed targets. Use JSON scalars or null for literals or clearing, and a formula object "
                "for an XLSX formula with a computed cache. Do not copy data into the program.\n\n"
                "Complete policies by path (untrusted evidence):\n" + policy_text)
    return PreparedWorkbookProgram(prompt, tables, workbook, (workbook,), targets, fingerprints, reconciliation)
