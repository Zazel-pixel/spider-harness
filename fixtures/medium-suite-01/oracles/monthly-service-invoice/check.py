import csv
import json
import re
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile


ROOT = Path.cwd().resolve()
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
MONTH = "2027-07"
START = "2027-07-01T00:00:00Z"
END = "2027-08-01T00:00:00Z"
CLIENT = "NL-FABLE"
DETAIL = "xl/worksheets/sheet2.xml"
TOTALS = "xl/worksheets/sheet3.xml"
RATES = "xl/worksheets/sheet1.xml"
WORKBOOK = "deliverables/monthly_service_invoice.xlsx"
SUMMARY = "deliverables/invoice-summary.json"
INPUTS = {
    "data/accounts.csv": "4fb399d6ae9ae42f221b8eea7b566f333a8628f56301e7e3f3018ac3b6d4706d",
    "data/service_events.csv": "ab0be216229991c4142a5bbf1aeda44800e14a58b229c9b62ef6c398653a2ae0",
    "policy/billing.md": "85473d877a987a13271a955d0d8a3dc5b2491d201ec723649d77bde582819e66",
}
STATIC_PARTS = {
    "xl/workbook.xml": "f0f6087024f9867e86e22c1ab4265323ada99b1eeb23af470c95110059edcc86",
    "xl/styles.xml": "0c89078e9f2f2dc322782ae45345be5e42196c1b3c4e95755a5a393cc0fa75be",
    "xl/theme/theme1.xml": "9e968b92413c2476890e4b0bd8d26b65f2062b211bde8ebb628ffdaafc6607b9",
    "xl/sharedStrings.xml": "188ef751ff00440752511a2b19781b8f4c4f53a52560765fc3c0cbef1fb25e4f",
    RATES: "1ceb543205311d6eb819c13a23b5c10a6b3461e61ed6985596d703949a1f35cf",
    "xl/worksheets/sheet4.xml": "926dd2ea03c979902b484a4c7e08625ca7f5ca3113013acfc43913539eaf2b8c",
    "_rels/.rels": "36bbaf34e0846f67b86aa35c5b10a86923d949c5c6ab7ef62003eccd92abc652",
    "xl/_rels/workbook.xml.rels": "264299acbfc53973605448af88e794ef4c32f01fdccd5e67dde2c57c9883c103",
    "[Content_Types].xml": "6504eeb795df1871721c9c56d76ab76119e1aca82802803f6b1ebb1e9aa41425",
}
LAYOUTS = {
    DETAIL: "fefeca7c1de0106fc8a977a389006f945633814b8870b5b14694b77a9d626d82",
    TOTALS: "65d86ad507218e53f939af1bd4984b0172159435f2a3a962c78506e8bebecf08",
}


def fixture_file(relative, limit):
    path = ROOT / relative
    assert path.is_file() and path.resolve() == path, f"Missing or invalid file: {relative}"
    assert path.stat().st_size <= limit, f"Unexpected file size: {relative}"
    return path


def xml(archive, name):
    assert archive.getinfo(name).file_size <= 150_000, f"Unexpected XLSX part size: {name}"
    raw = archive.read(name)
    declarations = raw.upper().replace(b"\0", b"")
    assert b"<!DOCTYPE" not in declarations and b"<!ENTITY" not in declarations, "Invalid worksheet XML"
    return ET.fromstring(raw)


def structure(element, skip_data=False):
    return (
        element.tag,
        sorted(element.attrib.items()),
        (element.text or "").strip(),
        [structure(child) for child in element if not (skip_data and child.tag == S + "sheetData")],
    )


def cells_of(sheet):
    assert sheet.tag == S + "worksheet", "Missing worksheet"
    data = sheet.find(S + "sheetData")
    assert data is not None, "Missing cell table"
    cells = {}
    previous_row = 0
    for row_node in data:
        assert row_node.tag == S + "row", "Invalid worksheet row"
        row = int(row_node.get("r", "0"))
        assert previous_row < row < 1000, "Invalid worksheet row order"
        previous_row = row
        previous_column = ""
        for cell in row_node:
            assert cell.tag == S + "c", "Unexpected row entry"
            address = cell.get("r", "")
            match = re.fullmatch(r"([A-Z])([1-9][0-9]*)", address)
            assert match and int(match[2]) == row, "Invalid worksheet cell reference"
            assert match[1] > previous_column, "Duplicate or misordered worksheet cell"
            assert len({child.tag for child in cell}) == len(cell), "Duplicate cell payload"
            previous_column = match[1]
            cells[address] = cell
    return cells


def rich_string(node):
    if node is None:
        return ""
    return (node.findtext(S + "t") or "") + "".join(
        run.findtext(S + "t") or "" for run in node.findall(S + "r")
    )


def literal_text(cell, shared):
    assert cell.find(S + "f") is None, "Expected a literal text cell"
    kind = cell.get("t")
    text = cell.findtext(S + "v")
    if kind == "inlineStr":
        return rich_string(cell.find(S + "is"))
    if kind == "s":
        assert text is not None and re.fullmatch(r"[0-9]{1,6}", text), "Invalid shared string index"
        index = int(text)
        assert 0 <= index < len(shared), "Invalid shared string index"
        return shared[index]
    assert kind == "str" and text is not None, "Expected a literal text cell"
    return text


def integer_value(cell):
    assert cell.get("t", "n") == "n", "Amounts and quantities must be numeric XLSX cells"
    value = cell.findtext(S + "v")
    assert value is not None and len(value) <= 48, "Missing stored numeric result"
    try:
        numeric = Decimal(value)
    except InvalidOperation as error:
        raise AssertionError("Invalid stored numeric value") from error
    assert numeric.is_finite() and abs(numeric) <= 10**12, "Invalid stored numeric value"
    assert numeric == numeric.to_integral_value(), "Expected an exact integer amount"
    return int(numeric)


def literal_integer(cell):
    assert cell.find(S + "f") is None, "Expected a literal number"
    return integer_value(cell)


def at(cells, address):
    assert address in cells, f"Missing workbook cell {address}"
    return cells[address]


def checked_formula(cell, expected):
    formula = cell.find(S + "f")
    assert formula is not None and not formula.attrib, f"Missing standard formula in {cell.attrib['r']}"
    source = formula.text or ""
    assert canonical_formula(source) == canonical_formula(expected), f"Incorrect Excel formula in {cell.attrib['r']}"


def canonical_formula(source):
    parts = re.split(r'("(?:[^"]|"")*")', source.strip())
    refs = r"(?<![A-Z0-9_])\$?([A-Z]+)\$?([0-9]+)(?![A-Z0-9_])"
    for index in range(0, len(parts), 2):
        parts[index] = re.sub(refs, r"\1\2", parts[index].upper())
    return "".join(parts)


def rounded(numerator, denominator):
    magnitude = (abs(numerator) * 2 + denominator) // (denominator * 2)
    return -magnitude if numerator < 0 else magnitude


def records(name):
    with (ROOT / name).open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def expected_rows(rate_cells, shared, account):
    rates = {}
    for row in range(2, 67):
        month, plan, service = (literal_text(at(rate_cells, f"{col}{row}"), shared) for col in "ABC")
        if (month, plan) == (MONTH, account["price_plan"]):
            rates[service] = (
                literal_integer(at(rate_cells, f"D{row}")),
                literal_text(at(rate_cells, f"E{row}"), shared) == "YES",
            )
    events = {}
    for event in records("data/service_events.csv"):
        key = event["event_id"]
        if key not in events or int(event["revision"]) > int(events[key]["revision"]):
            events[key] = event
    counts = dict.fromkeys(("other_client", "other_currency", "outside_period", "not_posted", "no_rate"), 0)
    rows = []
    for key, event in sorted(events.items()):
        service = event["service"]
        for excluded, reason in (
            (event["client_id"] != account["client_id"], "other_client"),
            (event["currency"] != account["currency"], "other_currency"),
            (not START <= event["metered_at"] < END, "outside_period"),
            (event["state"] != "posted", "not_posted"),
            (service not in rates, "no_rate"),
        ):
            if excluded:
                counts[reason] += 1
                break
        else:
            rate, taxable = rates[service]
            units = int(event["units_milli"])
            sign = -1 if event["kind"] == "credit" else 1
            net = rounded(units * rate * sign, 1000)
            tax = rounded(net * int(account["tax_basis_points"]), 10_000) if taxable else 0
            rows.append((key, service, units, rate, net, tax, net + tax))
    return rows, counts


def check_detail(cells, rows, shared):
    columns = ("EventID", "Service", "UnitsMilli", "RateCents", "NetCents", "TaxCents", "GrossCents")
    assert tuple(literal_text(at(cells, f"{col}1"), shared) for col in "ABCDEFG") == columns, "Detail headers changed"
    for col in "ABCDEFG":
        assert at(cells, f"{col}1").get("s") == "3", "Detail heading style changed"
    for row, expected in enumerate(rows, start=2):
        entry = [at(cells, f"{col}{row}") for col in "ABCDEFG"]
        assert [literal_text(cell, shared) for cell in entry[:2]] == list(expected[:2]), f"Wrong event or service on row {row}"
        assert [literal_integer(cell) for cell in entry[2:6]] == list(expected[2:6]), f"Wrong quantities or charges on row {row}"
        checked_formula(entry[6], f"E{row}+F{row}")
        assert integer_value(entry[6]) == expected[6], f"Wrong gross cache on row {row}"
        assert all(cell.get("s") == "1" for cell in entry[2:]), f"Detail amount style changed on row {row}"
    for address, cell in cells.items():
        if int(address[1:]) > len(rows) + 1 or address[0] not in "ABCDEFG":
            assert len(cell) == 0, f"Unexpected detail data in {address}"
    assert all(at(cells, f"{col}14").get("s") == "1" for col in "CDEFG"), "Detail row layout changed"


def check_totals(cells, rows, shared):
    assert set(cells) == {f"{col}{row}" for col in "AB" for row in range(1, 6)}, "Totals layout changed"
    assert literal_text(at(cells, "B1"), shared) == "Current invoice", "Totals heading changed"
    labels = ("Item", "Net cents", "Tax cents", "Gross cents", "Status")
    assert tuple(literal_text(at(cells, f"A{row}"), shared) for row in range(1, 6)) == labels, "Totals labels changed"
    assert all(at(cells, f"{col}1").get("s") == "3" for col in "AB"), "Totals header style changed"
    net, tax, gross = (sum(row[column] for row in rows) for column in (4, 5, 6))
    last = len(rows) + 1
    for row, (expression, amount) in enumerate((
        (f"SUM('Invoice Detail'!E2:E{last})", net),
        (f"SUM('Invoice Detail'!F2:F{last})", tax),
        ("B2+B3", gross),
    ), 2):
        cell = at(cells, f"B{row}")
        checked_formula(cell, expression)
        assert integer_value(cell) == amount, f"Wrong aggregate formula cache in B{row}"
        assert cell.get("s") == "1", f"Totals amount style changed in B{row}"
    status = "DUE" if gross > 0 else "CREDIT"
    cell = at(cells, "B5")
    checked_formula(cell, 'IF(B4>0,"DUE","CREDIT")')
    assert cell.get("t") == "str" and cell.findtext(S + "v") == status, "Incorrect status formula cache"
    return net, tax, gross, status


def unique(pairs):
    result = {}
    for key, value in pairs:
        assert key not in result, "The invoice summary contains a duplicate JSON key"
        result[key] = value
    return result


def main():
    for name, digest in INPUTS.items():
        path = fixture_file(name, 64_000)
        assert sha256(path.read_bytes()).hexdigest() == digest, f"Input modified: {name}"
    account = next(row for row in records("data/accounts.csv") if row["client_id"] == CLIENT)
    with ZipFile(fixture_file(WORKBOOK, 1_000_000)) as workbook:
        members = workbook.namelist()
        assert len(members) == len(set(members)) and set(members) == {*STATIC_PARTS, *LAYOUTS}, "Workbook package changed"
        for name, digest in STATIC_PARTS.items():
            assert workbook.getinfo(name).file_size <= 150_000, f"Workbook part too large: {name}"
            assert sha256(workbook.read(name)).hexdigest() == digest, f"Protected workbook part changed: {name}"
        sheets = {name: xml(workbook, name) for name in LAYOUTS}
        for name, digest in LAYOUTS.items():
            payload = repr(structure(sheets[name], skip_data=True)).encode()
            assert sha256(payload).hexdigest() == digest, f"Worksheet layout changed: {name}"
        shared = [rich_string(entry) for entry in xml(workbook, "xl/sharedStrings.xml").findall(S + "si")]
        rows, exclusions = expected_rows(cells_of(xml(workbook, RATES)), shared, account)
        check_detail(cells_of(sheets[DETAIL]), rows, shared)
        net, tax, gross, status = check_totals(cells_of(sheets[TOTALS]), rows, shared)
    actual = json.loads(fixture_file(SUMMARY, 8_000).read_text(encoding="utf-8"), object_pairs_hook=unique)
    expected = {
        "invoice_id": account["invoice_id"], "client_id": CLIENT, "period": MONTH,
        "currency": account["currency"], "included_events": len(rows),
        "excluded_by_reason": exclusions, "net_cents": net, "tax_cents": tax, "gross_cents": gross,
        "status": status,
    }
    assert actual == expected, "The invoice summary does not match the reconciliation"
    for name in ("included_events", "net_cents", "tax_cents", "gross_cents"):
        assert type(actual[name]) is int, f"Expected an integer for {name}"
    assert all(type(count) is int for count in actual["excluded_by_reason"].values()), "Expected integer exclusion totals"
    print("Monthly service invoice verified")


if __name__ == "__main__":
    main()
