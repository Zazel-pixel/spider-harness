"""Bounded XLSX previews and atomic cell updates to existing workbooks."""

from bisect import bisect_left
from collections.abc import Mapping
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
import math
import os
import posixpath
import re
import stat
from tempfile import NamedTemporaryFile
from urllib.parse import unquote, urlsplit
from xml.dom import Node, minidom
from xml.parsers.expat import ExpatError
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile

from .formulas import Formula, compile_formula, evaluate_formula
from .workspace import compact, test_path


_ARCHIVE_BYTES = 24 * 1024 * 1024
_EXPANDED_BYTES = 64 * 1024 * 1024
_XML_BYTES = 4 * 1024 * 1024
_MEMBERS = 2048
_MAX_ROW = 1_048_576
_MAX_COLUMN = 16_384
_TEXT_BYTES = 4096
_PREVIEW_BYTES = 4000
CELL_PREVIEW_PREFIX = "(partial cell preview; "
_BATCH_CELLS = 96
_ROW_GROUPS = 16
_BATCH_SHEET_BYTES = 16 * 1024 * 1024
_FORMULA_READS = 32_768
_FORMULA_DEPTH = 24
_REVIEW_SHEETS = 12
_REVIEW_CELLS = 4096
_REVIEW_XML_BYTES = 2 * 1024 * 1024
_REVIEW_VALUE_BYTES = 512 * 1024
_REVIEW_DIFF_BYTES = 6144
_REVIEW_SUMMARY_BYTES = 3072
_CELL = re.compile(r"\$?([A-Za-z]{1,3})\$?([1-9][0-9]{0,6})\Z")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_ESCAPED_TEXT = re.compile(r"_x([0-9A-Fa-f]{4})_")
_MISSING = object()


class WorkbookDiffBudgetExceeded(ValueError):
    """The complete worksheet diff cannot fit the output budget."""


def _coordinates(address):
    match = _CELL.fullmatch(address) if isinstance(address, str) else None
    if not match:
        raise ValueError("Supply an XLSX A1 cell reference")
    letters, row = match.groups()
    column = 0
    for letter in letters.upper():
        column = column * 26 + ord(letter) - ord("A") + 1
    if int(row) > _MAX_ROW or column > _MAX_COLUMN:
        raise ValueError("XLSX cell reference is outside the worksheet")
    return int(row), column


def _address(row, column):
    letters = ""
    while column:
        column, digit = divmod(column - 1, 26)
        letters = chr(ord("A") + digit) + letters
    return f"{letters}{row}"


def _bounds(reference):
    start, _, end = reference.partition(":")
    top, left = _coordinates(start)
    bottom, right = _coordinates(end or start)
    if top > bottom or left > right:
        raise ValueError("Invalid XLSX cell range")
    return top, left, bottom, right


def _children(parent, name):
    for node in parent.childNodes:
        if (node.nodeType == Node.ELEMENT_NODE and node.localName == name
                and node.namespaceURI == parent.namespaceURI):
            yield node


def _first(parent, name):
    return next(_children(parent, name), None)


def _element(parent, name):
    qualified = f"{parent.prefix}:{name}" if parent.prefix else name
    return parent.ownerDocument.createElementNS(parent.namespaceURI, qualified)


def _text(node):
    if node is None:
        return ""
    return "".join(child.data for child in node.childNodes
                   if child.nodeType in {Node.TEXT_NODE, Node.CDATA_SECTION_NODE})


def _rich_text(node):
    if node is None:
        return ""
    return _text(_first(node, "t")) + "".join(_text(_first(run, "t")) for run in _children(node, "r"))


def _literal_text(text):
    return _ESCAPED_TEXT.sub(lambda item: "_x005F_" + item[0][1:], text).replace("\r", "_x000D_")


def _decoded_text(text):
    if _ESCAPED_TEXT.search(text):
        decoded = _ESCAPED_TEXT.sub(lambda item: chr(int(item[1], 16)), text)
        text = decoded.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return text


def _validate_archive(archive):
    members = archive.infolist()
    if len(members) > _MEMBERS or sum(info.file_size for info in members) > _EXPANDED_BYTES:
        raise ValueError("Expanded XLSX archive exceeds the workspace limit")
    names = set()
    for info in members:
        name = info.orig_filename
        parts = name.rstrip("/").split("/")
        if (name in names or "\\" in name or "\x00" in name
                or any(part in {"", ".", ".."} for part in parts)
                or stat.S_ISLNK(info.external_attr >> 16)):
            raise ValueError("XLSX archive contains duplicate or unsafe entries")
        if info.flag_bits & 1 or info.compress_type not in {ZIP_STORED, ZIP_DEFLATED}:
            raise ValueError("Unsupported XLSX archive encryption or compression")
        names.add(name)


@contextmanager
def _open_workbook(workspace, path):
    target = workspace.path(path)
    if target.suffix.lower() != ".xlsx":
        raise ValueError("Select an existing .xlsx workbook")
    try:
        with os.fdopen(os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            original = os.fstat(file.fileno())
            if not stat.S_ISREG(original.st_mode) or original.st_size > _ARCHIVE_BYTES:
                raise ValueError("XLSX file must be regular and at most 24 MiB")
            with ZipFile(file) as archive:
                _validate_archive(archive)
                yield target, original, _Workbook(archive)
    except FileNotFoundError as error:
        raise ValueError("Select an existing .xlsx workbook") from error
    except (BadZipFile, ExpatError) as error:
        raise ValueError("Malformed XLSX archive or XML") from error


def _part_name(owner, target):
    url = urlsplit(target)
    if url.scheme or url.netloc or url.query or url.fragment:
        raise ValueError("XLSX relationships must remain inside the archive")
    name = unquote(url.path)
    if not name or "\\" in name or "\x00" in name:
        raise ValueError("Invalid XLSX relationship")
    joined = name.lstrip("/") if name.startswith("/") else posixpath.join(posixpath.dirname(owner), name)
    normal = posixpath.normpath(joined)
    if normal in {".", ".."} or normal.startswith("../"):
        raise ValueError("XLSX relationship leaves the archive")
    return normal


class _Workbook:
    def __init__(self, archive):
        self.archive = archive
        office = next((name for kind, name in self.relationships("").values()
                       if kind == "officeDocument"), "xl/workbook.xml")
        book = self.xml(office, "workbook")
        sheets = _first(book.documentElement, "sheets")
        if sheets is None:
            raise ValueError("XLSX workbook contains no sheets list")
        relationships = self.relationships(office)
        self.sheets = {}
        for node in _children(sheets, "sheet"):
            relation_id = next((attr.value for attr in node.attributes.values()
                                if attr.localName == "id" and attr.namespaceURI
                                and attr.namespaceURI.endswith("/relationships")), "")
            relation = relationships.get(relation_id)
            if relation and relation[0] == "worksheet":
                name = node.getAttribute("name")
                if not name or name in self.sheets:
                    raise ValueError("XLSX worksheet name must be unique")
                self.sheets[name] = (node.getAttribute("sheetId"), relation[1])
        self.shared_strings = next((name for kind, name in relationships.values()
                                    if kind == "sharedStrings"), None)
        self.calc_chain = next((name for kind, name in relationships.values() if kind == "calcChain"), None)

    def xml(self, name, expected):
        try:
            with self.archive.open(name) as part:
                data = part.read(_XML_BYTES + 1)
        except KeyError as error:
            raise ValueError(f"Missing XLSX part: {name}") from error
        if len(data) > _XML_BYTES:
            raise ValueError("XLSX XML part exceeds 4 MiB")
        declarations = data.replace(b"\x00", b"").upper()
        if b"<!DOCTYPE" in declarations or b"<!ENTITY" in declarations:
            raise ValueError("XLSX XML cannot declare entities or a doctype")
        document = minidom.parseString(data)
        if document.documentElement.localName != expected:
            raise ValueError(f"Unexpected XLSX XML part: {name}")
        return document

    def relationships(self, owner):
        parent, name = posixpath.split(owner)
        part = posixpath.join(parent, "_rels", f"{name}.rels")
        if part not in self.archive.NameToInfo:
            return {}
        root = self.xml(part, "Relationships").documentElement
        relationships = {}
        for item in _children(root, "Relationship"):
            if item.getAttribute("TargetMode").lower() == "external":
                continue
            kind = item.getAttribute("Type").rsplit("/", 1)[-1]
            if kind not in {"officeDocument", "worksheet", "sharedStrings", "calcChain"}:
                continue
            relationships[item.getAttribute("Id")] = kind, _part_name(owner, item.getAttribute("Target"))
        return relationships

    def select(self, sheet):
        if not self.sheets:
            raise ValueError("XLSX workbook contains no worksheets")
        if sheet is None:
            sheet = next(iter(self.sheets))
        if not isinstance(sheet, str) or sheet not in self.sheets:
            raise ValueError("Unknown worksheet name; read the workbook to list its sheets")
        sheet_id, name = self.sheets[sheet]
        document = self.xml(name, "worksheet")
        data = _first(document.documentElement, "sheetData")
        if data is None:
            raise ValueError("XLSX worksheet contains no sheet data")
        return sheet, sheet_id, name, document, data

    def strings(self):
        if self.shared_strings:
            root = self.xml(self.shared_strings, "sst").documentElement
            return tuple(_rich_text(item) for item in _children(root, "si"))
        return ()


def _rows(data):
    previous = 0
    for row in _children(data, "row"):
        number = int(row.getAttribute("r") or previous + 1)
        if not previous < number <= _MAX_ROW:
            raise ValueError("Invalid XLSX row coordinates or ordering")
        yield number, row
        previous = number


def _cells(row, number):
    previous = 0
    for cell in _children(row, "c"):
        reference = cell.getAttribute("r")
        cell_row, column = _coordinates(reference) if reference else (number, previous + 1)
        if cell_row != number or not previous < column <= _MAX_COLUMN:
            raise ValueError("Invalid XLSX cell coordinates or ordering")
        yield column, cell
        previous = column


def _shared_text(index, shared):
    if not index.isascii() or not index.isdecimal() or len(index) > 10 or int(index) >= len(shared):
        raise ValueError("Invalid XLSX shared string index")
    return shared[int(index)]


def _value(cell, shared, *, preview=False):
    shortened = False

    def field(text, limit):
        nonlocal shortened
        if preview and len(text.encode()) > limit:
            shortened = True
            return compact(text, limit)
        return text

    def display(text):
        return json.dumps(field(_decoded_text(text), 120), ensure_ascii=False)

    kind = cell.getAttribute("t")
    cached = _text(_first(cell, "v"))
    if kind == "inlineStr":
        value = display(_rich_text(_first(cell, "is")))
    elif kind == "s":
        value = display(_shared_text(cached, shared))
    elif kind == "b":
        value = {"0": "false", "1": "true"}.get(cached, "invalid boolean")
    elif kind in {"str", "d", "e"}:
        value = display(cached)
    elif cached and not _NUMBER.fullmatch(cached):
        value = display(cached)
    else:
        value = field(cached, 120) if cached else "(blank)"
    formula = _first(cell, "f")
    if formula is not None:
        expression = json.dumps(field(_text(formula), 100), ensure_ascii=False)
        value = f"formula {expression}; cached {value}"
    return value, shortened


def _sheet_preview_header(names, name, location, byte_limit):
    # Reserve room for a cell/row marker and a continuation even if names are long.
    overhead = len(f"Worksheets: \nWorksheet , {location}\n".encode())
    name_bytes = byte_limit - overhead - 60
    title = compact(json.dumps(name, ensure_ascii=False), min(600, name_bytes // 2))
    choices = ", ".join(json.dumps(item, ensure_ascii=False) for item in names)
    choices = compact(choices, min(600, name_bytes - len(title.encode())))
    return [f"Worksheets: {choices}", f"Worksheet {title}, {location}"]


def _row_preview(row_number, row, shared, byte_limit):
    fields = []
    used = 0
    partial = False
    for column, cell in _cells(row, row_number):
        if len(fields) == 12:
            break
        value, shortened = _value(cell, shared, preview=True)
        field = f"{_address(row_number, column)}={value}"
        width = len(field.encode())
        if used + (3 if fields else 0) + width > byte_limit:
            break
        used += (3 if fields else 0) + width
        fields.append((field, width))
        partial |= shortened
    else:
        if not partial:
            return " | ".join(field for field, _ in fields) or f"Row {row_number} is blank"

    marker = f"Row {row_number} partially shown"
    first = fields[0][0] if fields else field
    while fields and used + 3 + len(marker) > byte_limit:
        _, width = fields.pop()
        used -= width + (3 if fields else 0)
    remaining = byte_limit - len(marker) - 3
    if not fields and remaining >= first.index("=") + 6:
        return f"{compact(first, remaining)} | {marker}"
    return " | ".join([*(field for field, _ in fields), marker])


def read_sheet(workspace, path, *, sheet=None, start=1, cell=None, byte_limit=_PREVIEW_BYTES):
    """Return a cell or a paginated row preview within a UTF-8 byte limit."""
    if type(start) is not int or not 1 <= start <= _MAX_ROW:
        raise ValueError("The first worksheet row must be an integer from 1 to 1048576")
    if type(byte_limit) is not int or byte_limit < 128:
        raise ValueError("The XLSX preview limit must be at least 128 bytes")
    byte_limit = min(byte_limit, _PREVIEW_BYTES)
    with _open_workbook(workspace, path) as (_, _, book):
        name, _, _, _, data = book.select(sheet)
        shared = book.strings()
        if cell is not None:
            row_number, column = _coordinates(cell)
            address = _address(row_number, column)
            output = _sheet_preview_header(book.sheets, name, f"selected cell {address}", byte_limit)
            row = next((row for number, row in _rows(data) if number == row_number), None)
            target = next((entry for index, entry in _cells(row, row_number) if index == column), None) if row is not None else None
            value = _value(target, shared)[0] if target is not None else "(absent)"
            available = byte_limit - len(("\n".join(output) + f"\n{address}=").encode())
            if len(value.encode()) > available:
                marker = CELL_PREVIEW_PREFIX + "content truncated)"
                remainder = available - len(marker) - 1
                value = marker + (" " + compact(value, remainder) if remainder >= 4 else "")
            output.append(f"{address}={value}")
            return "\n".join(output)

        output = _sheet_preview_header(book.sheets, name, f"starting row {start}", byte_limit)
        rows = ((number, row) for number, row in _rows(data) if number >= start)
        current = next(rows, None)
        if current is None:
            return "\n".join([*output, "No rows at or after the requested row"])

        used = len("\n".join(output).encode())
        for added in range(20):
            row_number, row = current
            following = next(rows, None)
            footer = f"\nNext start row: {following[0]}" if following is not None else ""
            available = byte_limit - used - 1 - len(footer)
            line = _row_preview(row_number, row, shared, 800)
            width = len(line.encode())
            if width > available:
                if added:
                    output.append(f"Next start row: {row_number}")
                    return "\n".join(output)
                line = _row_preview(row_number, row, shared, available)
                width = len(line.encode())
            output.append(line)
            used += 1 + width
            if following is None:
                return "\n".join(output)
            current = following
        return "\n".join([*output, f"Next start row: {current[0]}"])


@dataclass(frozen=True)
class _CellSnapshot:
    value_type: str
    value: str
    formula: str | None
    attributes: tuple[tuple[str, str], ...]


def _snapshot_cell(cell, shared):
    kind = cell.getAttribute("t")
    formula = _first(cell, "f")
    stored = _first(cell, "v")
    value = _text(stored)
    if formula is not None and kind == "inlineStr":
        raise ValueError("An XLSX formula cannot have an inline string cache")
    if formula is not None and stored is None:
        kind = "uncached"
    elif kind == "inlineStr":
        kind, value = "text", _rich_text(_first(cell, "is"))
    elif kind == "s":
        kind, value = "text", _shared_text(value, shared)
    elif kind == "str":
        kind = "text"
    elif not value:
        kind = "blank"
    elif kind in {"", "n"} and _NUMBER.fullmatch(value):
        kind = "number"
    elif kind == "b" and value in {"0", "1", "false", "true"}:
        kind, value = "boolean", "true" if value in {"1", "true"} else "false"
    elif kind not in {"d", "e"}:
        raise ValueError("Unsupported or invalid XLSX review cell value")
    attributes = ()
    if formula is not None:
        attributes = tuple(sorted((attr.name, attr.value) for attr in formula.attributes.values()
                                  if attr.namespaceURI != "http://www.w3.org/2000/xmlns/"))
    return _CellSnapshot(kind, _decoded_text(value) if kind == "text" else value,
                         None if formula is None else _text(formula), attributes)


def snapshot_workbook(workspace, path):
    """Capture worksheet cells, formulas and stored caches without evaluating formulas."""
    with _open_workbook(workspace, path) as (_, _, book):
        if not 1 <= len(book.sheets) <= _REVIEW_SHEETS:
            raise ValueError("XLSX exceeds the worksheet count available for review")
        parts = [part for _, part in book.sheets.values()]
        if len(set(parts)) != len(parts):
            raise ValueError("Multiple XLSX worksheets reference the same archive part")
        if book.shared_strings:
            parts.append(book.shared_strings)
        try:
            size = sum(book.archive.getinfo(name).file_size for name in parts)
        except KeyError as error:
            raise ValueError("XLSX review worksheet or shared strings part is missing") from error
        if size > _REVIEW_XML_BYTES:
            raise ValueError("XLSX exceeds the worksheet XML size available for review")
        shared = book.strings()
        sheets = {}
        cells_left = _REVIEW_CELLS
        bytes_left = _REVIEW_VALUE_BYTES
        for name in book.sheets:
            bytes_left -= len(name.encode())
            if bytes_left < 0:
                raise ValueError("XLSX exceeds the cell value size available for review")
            _, _, _, document, data = book.select(name)
            cells = {}
            try:
                for row_number, row in _rows(data):
                    for column, cell in _cells(row, row_number):
                        if cells_left == 0:
                            raise ValueError("XLSX exceeds the cell count available for review")
                        cells_left -= 1
                        snapshot = _snapshot_cell(cell, shared)
                        fields = [snapshot.value, snapshot.formula or ""]
                        fields.extend(text for attr in snapshot.attributes for text in attr)
                        bytes_left -= sum(len(text.encode()) for text in fields)
                        if bytes_left < 0:
                            raise ValueError("XLSX exceeds the cell value size available for review")
                        cells[row_number, column] = snapshot
            finally:
                document.unlink()
            sheets[name] = cells
        return sheets


def _describe_cell(cell):
    if cell is None:
        return "(absent)"
    if cell.value_type in {"blank", "uncached"}:
        value = f"({cell.value_type})"
    elif cell.value_type in {"boolean", "number"}:
        value = cell.value
    else:
        value = json.dumps(cell.value, ensure_ascii=False)
        if cell.value_type != "text":
            value = ("date " if cell.value_type == "d" else "error ") + value
    if cell.formula is None:
        return value
    text = json.dumps("=" + cell.formula, ensure_ascii=False)
    if cell.attributes:
        text += " " + json.dumps(dict(cell.attributes), ensure_ascii=False, separators=(",", ":"))
    return f"formula {text} [cache {value}]"


def workbook_delta(before, after):
    """Return a complete cell-only comparison, or raise if it exceeds the review budget.

    None stands for an absent workbook. Format metadata is outside this comparison.
    """
    before = before if before is not None else {}
    after = after if after is not None else {}
    scope = "XLSX worksheet cells, formulas and caches only. Workbook metadata is outside this comparison."
    notes = []
    worksheet_changes = []
    formula_changes = []
    value_changes = []
    size = len(scope.encode())

    def append(section, line):
        nonlocal size
        size += len(line.encode()) + 1
        if size > _REVIEW_DIFF_BYTES:
            raise WorkbookDiffBudgetExceeded("Complete XLSX cell diff exceeds the review output budget")
        section.append(line)

    for name in sorted(before.keys() | after.keys()):
        label = json.dumps(name, ensure_ascii=False)
        if name not in before:
            append(worksheet_changes, f"Added worksheet {label}")
        if name not in after:
            append(worksheet_changes, f"Removed worksheet {label}")
        old_cells, new_cells = before.get(name, {}), after.get(name, {})
        transitions = {}
        for position in sorted(old_cells.keys() | new_cells.keys()):
            old, new = old_cells.get(position), new_cells.get(position)
            if old != new:
                transitions.setdefault((old, new), []).append(_address(*position))
        for (old, new), addresses in transitions.items():
            if len(addresses) > 1 and not notes:
                append(notes, "Comma-separated cells on one line each have the same before and after values.")
            change = f"{label}!{','.join(addresses)} {_describe_cell(old)} -> {_describe_cell(new)}"
            if (old is not None and old.formula is not None) or (new is not None and new.formula is not None):
                append(formula_changes, change)
            else:
                append(value_changes, change)
    changes = [*notes, *worksheet_changes, *formula_changes, *value_changes]
    if not changes:
        return "No XLSX cell or formula changes detected. " + scope
    return "\n".join([scope, *changes])


def workbook_change_summary(before, after):
    """Summarize changed cells, including formula cells with cache-only changes."""
    before = before if before is not None else {}
    after = after if after is not None else {}
    names = sorted(before.keys() | after.keys())
    changes, unchanged = [], []
    for name in names:
        old_cells, new_cells = before.get(name, {}), after.get(name, {})
        positions = [position for position in old_cells.keys() | new_cells.keys()
                     if old_cells.get(position) != new_cells.get(position)]
        state = "added" if name not in before else "removed" if name not in after else "modified"
        if not positions and state == "modified":
            unchanged.append(name)
            continue
        formula_cells = sum(any(cell is not None and cell.formula is not None
                                for cell in (old_cells.get(position), new_cells.get(position)))
                            for position in positions)
        rows = [row for row, _ in positions]
        record = {"sheet": name, "change": state, "changed_cells": len(positions), "formula_cells": formula_cells}
        if rows:
            record["first_row"], record["last_row"] = min(rows), max(rows)
        if state != "removed":
            record["start"] = record.get("first_row", 1)
        changes.append(record)

    summary = {"status": "partial", "changed_sheets": [], "unchanged_sheets": [], "omitted_sheets": len(names)}
    for field, entries in (("changed_sheets", changes), ("unchanged_sheets", unchanged)):
        for entry in entries:
            summary[field].append(entry)
            summary["omitted_sheets"] -= 1
            independent = json.dumps(summary, ensure_ascii=False, separators=(",", ":")).encode()
            if len(independent) > _REVIEW_SUMMARY_BYTES:
                summary[field].pop()
                summary["omitted_sheets"] += 1
    return summary


def _valid_text(text):
    if _INVALID_XML.search(text) or len(text.encode()) > _TEXT_BYTES:
        raise ValueError("XLSX text must have valid XML characters and at most 4096 UTF-8 bytes")


def _literal_value(value):
    if isinstance(value, str):
        _valid_text(value)
    elif type(value) is float:
        if not math.isfinite(value):
            raise ValueError("XLSX numeric values must be finite")
    elif type(value) is int:
        if abs(value) >= 10 ** 15:
            raise ValueError("Use literal text for integers with more than 15 digits")
    elif value is not None and type(value) is not bool:
        raise ValueError("XLSX cells accept text, numbers, booleans or null")
    return value


def _updates(cells, limit=32):
    if not isinstance(cells, (Mapping, list)) or not 1 <= len(cells) <= limit:
        raise ValueError(f"Supply between 1 and {limit} XLSX cells")
    if isinstance(cells, Mapping):
        cells = [{"cell": address, "value": value} for address, value in cells.items()]
    result = {}
    for edit in cells:
        if not isinstance(edit, dict) or set(edit) not in ({"cell", "value"}, {"cell", "formula"}):
            raise ValueError("Supply cell/value or cell/formula objects, or a mapping of A1 references to values")
        position = _coordinates(edit["cell"])
        if position in result:
            raise ValueError("An XLSX cell is listed more than once")
        result[position] = (_literal_value(edit["value"]) if "value" in edit
                            else compile_formula(edit["formula"]))
    return result


def _protect_ranges(sheet, data, positions):
    ranges = _first(sheet, "mergeCells")
    if ranges is not None:
        for node in _children(ranges, "mergeCell"):
            top, left, bottom, right = _bounds(node.getAttribute("ref"))
            if any(top <= row <= bottom and left <= column <= right and (row, column) != (top, left)
                   for row, column in positions):
                raise ValueError("Only the top-left cell of a merged range can be filled")
    for row_number, row in _rows(data):
        for column, cell in _cells(row, row_number):
            formula = _first(cell, "f")
            if formula is None or formula.getAttribute("t") not in {"shared", "array", "dataTable"}:
                continue
            reference = formula.getAttribute("ref") or _address(row_number, column)
            top, left, bottom, right = _bounds(reference)
            if any(top <= y <= bottom and left <= x <= right for y, x in positions):
                raise ValueError("Filling part of a shared, array or data-table formula would invalidate it")


def _get_or_add(parent, entries, index, kind, attributes):
    keys, nodes = entries
    at = bisect_left(keys, index)
    if at < len(keys) and keys[at] == index:
        return nodes[at]
    node = _element(parent, kind)
    for name, value in attributes.items():
        node.setAttribute(name, str(value))
    anchor = nodes[at] if at < len(nodes) else _first(parent, "extLst")
    parent.insertBefore(node, anchor)
    keys.insert(at, index)
    nodes.insert(at, node)
    return node


def _set_value(cell, value, *, formula=None):
    removed_formula = _first(cell, "f") is not None
    for name in ("f", "v", "is"):
        old = _first(cell, name)
        if old is not None:
            cell.removeChild(old).unlink()
    if cell.hasAttribute("t"):
        cell.removeAttribute("t")
    anchor = _first(cell, "extLst")
    if formula is not None:
        _valid_text(formula.source)
        node = _element(cell, "f")
        node.appendChild(cell.ownerDocument.createTextNode(formula.source))
        cell.insertBefore(node, anchor)
        if value is None:
            value = Decimal(0)
    if value is None:
        return removed_formula
    if isinstance(value, str) and formula is None:
        cell.setAttribute("t", "inlineStr")
        content = _element(cell, "is")
        text = _element(cell, "t")
        text.setAttributeNS("http://www.w3.org/XML/1998/namespace", "xml:space", "preserve")
        text.appendChild(cell.ownerDocument.createTextNode(_literal_text(value)))
        content.appendChild(text)
    else:
        content = _element(cell, "v")
        if isinstance(value, str):
            _valid_text(value)
            cell.setAttribute("t", "str")
            value = _literal_text(value)
        elif type(value) is bool:
            cell.setAttribute("t", "b")
            value = int(value)
        elif isinstance(value, Decimal) and not math.isfinite(float(value)):
            raise ValueError("XLSX formula result is outside the numeric range")
        content.appendChild(cell.ownerDocument.createTextNode(str(value)))
    cell.insertBefore(content, anchor)
    return removed_formula and formula is None


def _entry_lists(items):
    return [key for key, _ in items], [node for _, node in items]


def _fill_sheet(document, data, updates, computed):
    sheet = document.documentElement
    _protect_ranges(sheet, data, updates)
    removed = set()
    rows = _entry_lists(list(_rows(data)))
    columns = {}
    for (number, column), value in sorted(updates.items()):
        row = _get_or_add(data, rows, number, "row", {"r": number})
        if number not in columns:
            columns[number] = _entry_lists(list(_cells(row, number)))
        address = _address(number, column)
        cell = _get_or_add(row, columns[number], column, "c", {"r": address})
        if isinstance(value, Formula):
            _set_value(cell, computed[number, column], formula=value)
        elif _set_value(cell, value):
            removed.add(address)
    dimension = _first(sheet, "dimension")
    if dimension is not None:
        top, left, bottom, right = _bounds(dimension.getAttribute("ref"))
        for y, x in updates:
            top, left, bottom, right = min(top, y), min(left, x), max(bottom, y), max(right, x)
        start, end = _address(top, left), _address(bottom, right)
        dimension.setAttribute("ref", start if start == end else f"{start}:{end}")
    return removed


def _update_calc_chain(book, removed, written):
    chain = book.xml(book.calc_chain, "calcChain")
    root = chain.documentElement
    current = previous = None
    existing = set()
    changed = False
    for entry in list(_children(root, "c")):
        current = entry.getAttribute("i") or current
        key = current, entry.getAttribute("r").upper()
        if key in removed:
            root.removeChild(entry).unlink()
            changed = True
        else:
            if current is not None and current != previous and not entry.hasAttribute("i"):
                entry.setAttribute("i", current)
            previous = current
            existing.add(key)
    for sheet_id, address in written:
        if (sheet_id, address) not in existing:
            entry = _element(root, "c")
            entry.setAttribute("r", address)
            entry.setAttribute("i", sheet_id)
            root.insertBefore(entry, _first(root, "extLst"))
            changed = True
    return chain.toxml(encoding="UTF-8") if changed else None


def _stored_value(cell, get_strings):
    kind = cell.getAttribute("t")
    text = _text(_first(cell, "v"))
    if kind == "inlineStr":
        value = _rich_text(_first(cell, "is"))
    elif kind == "s":
        value = _shared_text(text, get_strings())
    elif kind == "str":
        value = text
    elif kind in {"", "n"}:
        if not text:
            return None
        if len(text) > 128 or not _NUMBER.fullmatch(text):
            raise ValueError("Invalid XLSX numeric input")
        try:
            number = Decimal(text)
        except InvalidOperation as error:
            raise ValueError("Invalid XLSX numeric input") from error
        if not math.isfinite(float(number)):
            raise ValueError("XLSX numeric input is outside the supported range")
        return number
    elif kind == "b" and text in {"0", "1"}:
        return text == "1"
    else:
        raise ValueError("Unsupported XLSX input cell type")
    value = _decoded_text(value)
    _valid_text(value)
    return value


def _formula_values(book, load, changes):
    targets = [(name, position) for name, updates in changes.items()
               for position, item in updates.items() if isinstance(item, Formula)]
    if not targets:
        return {}
    shared = None
    indices = {}
    cache = {}
    active = set()
    remaining = _FORMULA_READS
    names = {}
    for name in book.sheets:
        names.setdefault(name.casefold(), []).append(name)

    def strings():
        nonlocal shared
        if shared is None:
            shared = book.strings()
        return shared

    def read_cell(name, address):
        nonlocal remaining
        remaining -= 1
        if remaining < 0:
            raise ValueError("XLSX formula read budget exceeded")
        if name not in book.sheets:
            matches = names.get(name.casefold(), [])
            if len(matches) != 1:
                raise ValueError(f"Unknown or ambiguous XLSX worksheet: {name}")
            name = matches[0]
        return resolve(name, _coordinates(address))

    def resolve(name, position):
        key = name, position
        if key in cache:
            return cache[key]
        if key in active:
            raise ValueError(f"Circular XLSX formula reference: {name}!{_address(*position)}")
        if len(active) >= _FORMULA_DEPTH:
            raise ValueError("XLSX formula dependency depth exceeded")
        item = changes.get(name, {}).get(position, _MISSING)
        if item is _MISSING:
            if name not in indices:
                _, _, _, _, data = load(name)
                indices[name] = {(row_num, column): cell for row_num, row in _rows(data)
                                 for column, cell in _cells(row, row_num)}
            cell = indices[name].get(position)
            formula = None if cell is None else _first(cell, "f")
            if formula is not None:
                if formula.getAttribute("t") not in {"", "normal"}:
                    raise ValueError("Cannot recalculate a referenced shared, array or data-table formula")
                item = compile_formula(_text(formula))
            else:
                item = None if cell is None else _stored_value(cell, strings)
        if isinstance(item, Formula):
            active.add(key)
            try:
                item = evaluate_formula(item, name, read_cell)
            finally:
                active.remove(key)
            if item is None:
                item = Decimal(0)
        elif type(item) in {int, float}:
            item = Decimal(str(item))
        cache[key] = item
        return item

    try:
        return {key: resolve(*key) for key in targets}
    except RecursionError as error:
        raise ValueError("XLSX formula dependency depth exceeded") from error


def _fingerprint(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _replace(workspace, path, target, original, archive, parts):
    if any(len(part) > _XML_BYTES for part in parts.values()):
        raise ValueError("Updated XLSX XML part would exceed 4 MiB")
    members = archive.infolist()
    expanded = sum(len(parts[member.filename]) if member.filename in parts else member.file_size
                   for member in members)
    if expanded > _EXPANDED_BYTES:
        raise ValueError("Updated XLSX archive would exceed its expanded size limit")
    with NamedTemporaryFile(prefix=".gamma-xlsx-", dir=target.parent, delete=False) as handle:
        temp = handle.name
        try:
            with ZipFile(handle, "w") as rewritten:
                rewritten.comment = archive.comment
                for member in members:
                    content = parts[member.filename] if member.filename in parts else archive.read(member)
                    rewritten.writestr(copy(member), content)
            handle.flush()
            if handle.tell() > _ARCHIVE_BYTES:
                raise ValueError("Updated XLSX archive would exceed 24 MiB")
            os.fchmod(handle.fileno(), stat.S_IMODE(original.st_mode))
            os.fsync(handle.fileno())
            if workspace.path(path) != target or _fingerprint(target.stat()) != _fingerprint(original):
                raise RuntimeError("Workbook changed during the proposed edit")
            os.replace(temp, target)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)


def _commit_cells(workspace, path, groups):
    with _open_workbook(workspace, path) as (target, original, book):
        if not workspace.test_edits and test_path(path):
            raise ValueError("Changing an existing test requires --allow-test-edits")
        loaded = {}
        loaded_parts = set()
        loaded_bytes = 0

        def load(name):
            nonlocal loaded_bytes
            if name is None:
                name = next(iter(book.sheets), None)
            if name not in loaded:
                if name in book.sheets:
                    part = book.sheets[name][1]
                    if part in loaded_parts:
                        raise ValueError("Multiple XLSX worksheets reference the same archive part")
                    info = book.archive.NameToInfo.get(part)
                    if info is not None:
                        loaded_bytes += info.file_size
                        if loaded_bytes > _BATCH_SHEET_BYTES:
                            raise ValueError("XLSX update exceeds the 16 MiB worksheet inspection budget")
                    loaded_parts.add(part)
                loaded[name] = book.select(name)
            return loaded[name]

        changes = {load(name)[0]: updates for name, updates in groups.items()}
        caches = _formula_values(book, load, changes)
        parts = {}
        removed = set()
        written = []
        for name, updates in changes.items():
            _, sheet_id, part, document, data = load(name)
            computed = {position: caches[name, position] for position, item in updates.items()
                        if isinstance(item, Formula)}
            removed.update((sheet_id, address) for address in _fill_sheet(document, data, updates, computed))
            written.extend((sheet_id, _address(*position)) for position in computed)
            parts[part] = document.toxml(encoding="UTF-8")
        if book.calc_chain and (removed or written):
            chain = _update_calc_chain(book, removed, written)
            if chain is not None:
                parts[book.calc_chain] = chain
        _replace(workspace, path, target, original, book.archive, parts)
    return tuple(changes)


def fill_cells(workspace, path, sheet, cells):
    """Atomically set literals or formulas in up to 32 cells on one worksheet."""
    if sheet is not None and not isinstance(sheet, str):
        raise ValueError("Unknown worksheet name; read the workbook to list its sheets")
    if sheet is not None and isinstance(cells, list):
        edits = []
        for edit in cells:
            if isinstance(edit, dict) and "sheet" in edit:
                if edit["sheet"] != sheet:
                    raise ValueError("Cell worksheet disagrees with the selected worksheet")
                edit = {key: value for key, value in edit.items() if key != "sheet"}
            edits.append(edit)
        cells = edits
    changes = _updates(cells)
    (name,) = _commit_cells(workspace, path, {sheet: changes})
    return f"Updated {len(changes)} cells in worksheet {json.dumps(name, ensure_ascii=False)}"


def apply_cells(workspace, path, edits):
    """Apply one workbook transaction and calculate the caches of edited formulas.

    Referenced formulas are evaluated from the proposed inputs when needed.
    Caches and formulas outside the edited cells are preserved.
    """
    if not isinstance(edits, list) or not 1 <= len(edits) <= _BATCH_CELLS:
        raise ValueError(f"Supply between 1 and {_BATCH_CELLS} XLSX edits")
    groups = {}
    for edit in edits:
        if not isinstance(edit, dict) or set(edit) not in ({"sheet", "cell", "value"}, {"sheet", "cell", "formula"}):
            raise ValueError("Supply objects with sheet, cell and either value or formula")
        name = edit["sheet"]
        if not isinstance(name, str) or not name:
            raise ValueError("Every XLSX edit requires an explicit worksheet name")
        groups.setdefault(name, []).append({key: value for key, value in edit.items() if key != "sheet"})
    names = _commit_cells(workspace, path, {name: _updates(cells, _BATCH_CELLS)
                                           for name, cells in groups.items()})
    return f"Updated {len(edits)} cells across {len(names)} worksheets"


def apply_rows(workspace, path, groups):
    """Apply groups of consecutive rows as one ordinary workbook transaction."""
    if not isinstance(groups, list) or not 1 <= len(groups) <= _ROW_GROUPS:
        raise ValueError(f"Supply between 1 and {_ROW_GROUPS} XLSX row groups")
    edits = []
    for group in groups:
        if not isinstance(group, dict) or set(group) != {"sheet", "start", "rows"}:
            raise ValueError("Supply XLSX row groups with sheet, start and rows")
        first_row, first_column = _coordinates(group["start"])
        rows = group["rows"]
        if not isinstance(rows, list) or not rows:
            raise ValueError("Each XLSX group must contain rows")
        if len(rows) > _BATCH_CELLS or first_row + len(rows) - 1 > _MAX_ROW:
            raise ValueError("XLSX row group exceeds the worksheet or batch limits")
        for row, values in enumerate(rows, start=first_row):
            if not isinstance(values, list) or not values:
                raise ValueError("Each XLSX row must be a non-empty array of cells")
            if first_column + len(values) - 1 > _MAX_COLUMN or len(edits) + len(values) > _BATCH_CELLS:
                raise ValueError("XLSX row group exceeds the worksheet or batch limits")
            for column, value in enumerate(values, start=first_column):
                edit = {"sheet": group["sheet"], "cell": _address(row, column)}
                if isinstance(value, dict):
                    if set(value) != {"formula"}:
                        raise ValueError("An XLSX row object must contain only a formula")
                    edit["formula"] = value["formula"]
                else:
                    edit["value"] = value
                edits.append(edit)
    return apply_cells(workspace, path, edits)
