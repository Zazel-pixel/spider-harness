"""Lossless, bounded worksheet cell deltas for a workbook review packet."""

from collections import Counter
import json
import re

from .xlsx import _REVIEW_CELLS, _REVIEW_DIFF_BYTES, _REVIEW_SHEETS, _REVIEW_VALUE_BYTES, _address


COMPACT_WORKBOOK_DIFF_GUIDE = (
    'For the compact workbook diff, each sheet has before templates [comma-separated columns, old states] and rows '
    '[row, before index, new states in column order]. Absent cells are null. Scalars are literals; '
    '[type, raw text if present] preserves other values. Formula states are '
    '["f", formula text or template index, stored cache, optional attributes]. '
    'Replace {row} with the worksheet row in indexed formulas only. All indices start at zero.'
)

_QUOTED = re.compile(r'''("(?:[^"]|"")*"|'(?:[^']|'')*')''')
_RELATIVE_ROW = re.compile(r"(?<![\w$])(\$?[A-Za-z]{1,3})([1-9][0-9]{0,6})(?![\w!(])")
_INTEGER = re.compile(r"0|-?[1-9][0-9]{0,14}")
_ROW_MARKER = "{row}"


def _encoded_bytes(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def _check_snapshot(book):
    if len(book) > _REVIEW_SHEETS or sum(len(cells) for cells in book.values()) > _REVIEW_CELLS:
        raise ValueError("Workbook exceeds the worksheet or cell count available for review")
    size = 0
    for name, cells in book.items():
        size += len(name.encode())
        if size > _REVIEW_VALUE_BYTES:
            raise ValueError("Workbook exceeds the cell data size available for review")
        for cell in cells.values():
            fields = [cell.value, cell.formula or ""]
            fields.extend(text for attribute in cell.attributes for text in attribute)
            size += sum(len(text.encode()) for text in fields)
            if size > _REVIEW_VALUE_BYTES:
                raise ValueError("Workbook exceeds the cell data size available for review")


def _changed_rows(old, new):
    rows = {}
    for row, column in sorted(old.keys() | new.keys()):
        before, after = old.get((row, column)), new.get((row, column))
        if before != after:
            letter = _address(row, column).removesuffix(str(row))
            rows.setdefault(row, []).append((letter, before, after))
    return rows


def _formula_template(formula, row):
    if not formula or _ROW_MARKER in formula:
        return formula
    number = str(row)

    def replace_reference(match):
        return match[1] + _ROW_MARKER if match[2] == number else match[0]

    pieces = _QUOTED.split(formula)
    pieces[::2] = [_RELATIVE_ROW.sub(replace_reference, part) for part in pieces[::2]]
    return "".join(pieces)


def _formula_templates(all_rows):
    counts = Counter()
    original_bytes = Counter()
    for rows in all_rows.values():
        for row, cells in rows.items():
            for _, before, after in cells:
                for cell in (before, after):
                    if cell is None or cell.formula is None:
                        continue
                    template = _formula_template(cell.formula, row)
                    if template != cell.formula:
                        counts[template] += 1
                        original_bytes[template] += _encoded_bytes(cell.formula)
    selected = {}
    for template, count in counts.items():
        index = len(selected)
        if count > 1 and _encoded_bytes(template) + count * len(str(index)) + 1 < original_bytes[template]:
            selected[template] = index
    return selected


def _state(cell, row, formulas):
    if cell is None:
        return None
    kind, text = cell.value_type, cell.value
    if kind == "text":
        literal = text
    elif kind == "number" and _INTEGER.fullmatch(text):
        literal = int(text)
    elif kind == "boolean" and text in {"true", "false"}:
        literal = text == "true"
    else:
        literal = [kind, text] if text else [kind]
    if cell.formula is None:
        return literal
    template = _formula_template(cell.formula, row)
    formula = formulas.get(template, cell.formula) if template != cell.formula else cell.formula
    result = ["f", formula, literal]
    if cell.attributes:
        result.append(dict(cell.attributes))
    return result


def _encode_rows(rows, formulas):
    before_patterns = []
    pattern_indices = {}
    changes = []
    for row, cells in rows.items():
        columns, before, after = zip(*cells, strict=True)
        values = [_state(cell, row, formulas) for cell in before]
        layout = [",".join(columns), values]
        # A previous formula may differ by row yet use the same encoded template.
        key = json.dumps(layout, ensure_ascii=False, separators=(",", ":"))
        index = pattern_indices.get(key)
        if index is None:
            index = len(before_patterns)
            pattern_indices[key] = index
            before_patterns.append(layout)
        changes.append([row, index, [_state(cell, row, formulas) for cell in after]])
    return {"before": before_patterns, "rows": changes}


def compact_workbook_delta(before, after):
    """Return exact cell, formula and cache transitions, or reject an oversized diff."""
    before = {} if before is None else before
    after = {} if after is None else after
    _check_snapshot(before)
    _check_snapshot(after)
    all_rows = {name: _changed_rows(before.get(name, {}), after.get(name, {}))
                for name in sorted(before.keys() | after.keys())}
    formulas = _formula_templates(all_rows)
    sheets = {}
    for name, rows in all_rows.items():
        if name not in before or name not in after or rows:
            encoded = _encode_rows(rows, formulas)
            if name not in before:
                encoded["change"] = "added"
            elif name not in after:
                encoded["change"] = "removed"
            sheets[name] = encoded
    result = {"formula_templates": list(formulas), "sheets": sheets}
    if _encoded_bytes(result) > _REVIEW_DIFF_BYTES:
        raise ValueError("Complete compact XLSX diff exceeds the review output budget")
    return result
