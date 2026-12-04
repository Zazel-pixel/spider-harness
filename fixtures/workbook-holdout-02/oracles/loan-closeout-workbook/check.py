import csv
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile


S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
BOOK = "deliverables/cloture_prets.xlsx"
FILES = ("data/affectations.csv", "data/cloture.json", "policy/cloture.md")
SUMMARY, EXCEPTIONS, MOVEMENTS, EQUIPMENT, SITES = [
    f"xl/worksheets/sheet{i}.xml" for i in range(1, 6)
]
EDITABLE = {
    SUMMARY: {f"{col}{row}" for row in range(2, 12) for col in "BC"},
    EXCEPTIONS: {f"{col}{row}" for row in range(2, 12) for col in "ABCDEF"},
}
SEAL = {
    "files": {
        "data/affectations.csv": "6ad06a9c0348a8b9e00890586a4d20c72990786deaf1b98c7630a7c5fe3b8ef7",
        "data/cloture.json": "f466775579d36b6df0667f8b28a25d4fbfd94c85fc0d11c2541344ddeaa00194",
        "policy/cloture.md": "42ae27d71aa17558afa2c6984f23603de1264d507043beb0de4ffa2ef57ebbed"
    },
    "parts": {
        "xl/workbook.xml": "9a86d13ff9fa8fffbeea80d3c805d65b6db6c48844a28a94af5197c1764e7179",
        "xl/styles.xml": "19c2b674c6e00b6e88d7c515dedbfe17cf38e9bec5fa84a9bc4ca52c8c0bf4ee",
        "xl/theme/theme1.xml": "9e968b92413c2476890e4b0bd8d26b65f2062b211bde8ebb628ffdaafc6607b9",
        "xl/sharedStrings.xml": "188ef751ff00440752511a2b19781b8f4c4f53a52560765fc3c0cbef1fb25e4f",
        "xl/worksheets/sheet3.xml": "6d526a4602477d2434b12af1055b08a203cdb4a13c4fbbd1781e376e954fa843",
        "xl/worksheets/sheet4.xml": "a7cf6106189774cc369feff4f52ab603bf8a97a7b3d4e2feabb57816f7b4848f",
        "xl/worksheets/sheet5.xml": "4e9614b8b9b63cfc5c691a98cc9389eff8fdcd1b238df4adb9f3bdca3ad1c229",
        "_rels/.rels": "3876c885dc4afdf8064cbf3dd8bfbf314408f1a690be92457ad3f11c9bc404fb",
        "xl/_rels/workbook.xml.rels": "a0037876873baad2983f18238aca59bb662b8bd60a5691816878ac14641ae528",
        "[Content_Types].xml": "3739a5e3d9a0d23fcf165699a58c10d89900a546ccc6fdd86a01e5ef78242515"
    },
    "layouts": {
        "xl/worksheets/sheet1.xml": "485f912a82924582a6a9d7842c904750616c0938bd9da3c7a5073175aef7d036",
        "xl/worksheets/sheet2.xml": "46e7ec8269355a189a07cc4ba816ff79b842fe8e6e759289c35a752ca60a22e9"
    }
}


def sha(content):
    return sha256(content).hexdigest()


def read_xml(archive, name):
    raw = archive.read(name)
    text = raw.upper().replace(b"\0", b"")
    assert b"<!DOCTYPE" not in text and b"<!ENTITY" not in text, "Unexpected XML declaration"
    return ET.fromstring(raw)


def protected_tree(node, editable):
    attributes = dict(node.attrib)
    if node.tag == S + "c" and attributes.get("r") in editable:
        assert all(child.tag in {S + "f", S + "v", S + "is"} for child in node), "Métadonnées de cellule modifiées"
        attributes.pop("t", None)
        return node.tag, sorted(attributes.items())
    text = node.text or ""
    return (node.tag, sorted(attributes.items()), text if not len(node) else text.strip(),
            [protected_tree(child, editable) for child in node])


def layout_digest(archive, sheet):
    return sha(json.dumps(protected_tree(read_xml(archive, sheet), EDITABLE[sheet]), ensure_ascii=False).encode())


def seal(root):
    with ZipFile(root / BOOK) as workbook:
        return {
            "files": {path: sha((root / path).read_bytes()) for path in FILES},
            "parts": {part: sha(workbook.read(part)) for part in workbook.namelist() if part not in EDITABLE},
            "layouts": {part: layout_digest(workbook, part) for part in EDITABLE},
        }


def window(workbook, name):
    result = {}
    data = read_xml(workbook, name).find(S + "sheetData")
    assert data is not None, "Missing worksheet cells"
    for row in data:
        for cell in row:
            address = cell.get("r", "")
            assert address not in result, "Duplicate worksheet cell"
            assert len({child.tag for child in cell}) == len(cell), "Duplicate worksheet cell payload"
            result[address] = cell
    return result


def contents(cell, shared):
    kind = cell.get("t", "n")
    value = cell.findtext(S + "v")
    if kind == "inlineStr":
        return "".join(node.text or "" for node in cell.iter(S + "t"))
    if kind == "s":
        assert value is not None and value.isdigit() and int(value) < len(shared), "Invalid shared string"
        return shared[int(value)]
    if kind in {"str", "d"}:
        return value or ""
    assert kind == "n", f"Unexpected cell type in {cell.attrib['r']}"
    if value is None or value == "":
        return ""
    try:
        number = Decimal(value)
    except InvalidOperation as error:
        raise AssertionError("Invalid stored number") from error
    assert number.is_finite() and abs(number) < 10**9 and number == number.to_integral_value(), "Invalid stored units"
    return int(number)


def rows(cells, columns, end, shared):
    return [tuple(contents(cells[f"{column}{row}"], shared) for column in columns)
            for row in range(2, end + 1)]


def expected_rows(root, movements, equipment, sites):
    cutoff = datetime.fromisoformat(json.loads((root / FILES[1]).read_text())["cutoff_utc"])
    with (root / FILES[0]).open(newline="") as stream:
        assignments = list(csv.DictReader(stream))
    base = {item: (site, state) for item, _label, site, state in equipment}
    dated = defaultdict(list)
    for entry in assignments:
        date = datetime.fromisoformat(entry["effectif_utc"])
        if date <= cutoff:
            dated[entry["materiel"]].append((date, entry["site"]))
    dest = {item: max(dated[item])[1] if dated[item] else reference for item, (reference, _) in base.items()}

    issues, eligible = {}, defaultdict(list)
    active = Counter()

    def exclude(event, reason):
        issues[event[0]] = (event[0], reason, event[6], "", event[7], 1)

    for event in movements:
        if datetime.fromisoformat(event[4]) > cutoff:
            exclude(event, "HORS_CLOTURE")
        else:
            eligible[event[1]].append(event)
    for candidates in eligible.values():
        latest = max(event[2] for event in candidates)
        seen = set()
        for event in sorted(candidates):
            key = event[1:]
            if key in seen:
                exclude(event, "DOUBLON")
                continue
            seen.add(key)
            _event_id, _loan, revision, state, _at, item, declared, units = event
            if revision != latest:
                exclude(event, "REVISION_DEPASSEE")
            elif state != "PRET":
                exclude(event, {"ANNULE": "ANNULE_CLOTURE", "RETOUR": "RETOUR_CLOTURE"}[state])
            elif base[item][1] == "QUARANTAINE":
                exclude(event, "QUARANTAINE")
            else:
                location = dest[item]
                active[location] += units
                if declared != location:
                    issues[event[0]] = (event[0], "REAFFECTATION_SITE", declared, location, units, 0)
    planned = [issues[key] for key in sorted(issues)]
    assert len(planned) == 10, "The frozen journal does not yield ten exceptions"
    report = [(active[site], "ALERTE" if active[site] > threshold else "OK")
              for site, _label, threshold in sites]
    units = sum(active.values())
    excluded = sum(row[-1] for row in planned)
    return planned, report + [(units, "ACTIF" if units else "VIDE"), (excluded, "À POINTER" if excluded else "OK")]


def normalize(formula):
    pieces = re.split(r'("[^"]*")', (formula or "").strip().lstrip("="))
    for index in range(0, len(pieces), 2):
        pieces[index] = re.sub(r"\s|[$']", "", pieces[index].upper())
    return "".join(pieces)


def formula_at(cells, address):
    formula = cells[address].find(S + "f")
    assert formula is not None and not formula.attrib, f"Synthese!{address} doit conserver une formule"
    return normalize(formula.text)


def check_formulas(cells):
    for row in range(2, 10):
        address = f"B{row}"
        expression = formula_at(cells, address)
        terms = re.findall(r"([+-]?)(SUMIFS\([^()]+\))", expression)
        required = Counter({
            ("+", f"SUMIFS(MOUVEMENTS!H2:H87,MOUVEMENTS!G2:G87,A{row})"): 1,
            ("-", f"SUMIFS(EXCEPTIONS!E2:E11,EXCEPTIONS!C2:C11,A{row})"): 1,
            ("+", f"SUMIFS(EXCEPTIONS!E2:E11,EXCEPTIONS!D2:D11,A{row})"): 1,
        })
        assert "".join(sign + term for sign, term in terms) == expression and Counter(
            (sign or "+", term) for sign, term in terms
        ) == required, f"Synthese!{address} doit réconcilier le journal et les corrections du site via SUMIFS"
        state = formula_at(cells, f"C{row}")
        assert state in {f'IF(B{row}>SITES!C{row},"ALERTE","OK")',
                         f'IF(B{row}<=SITES!C{row},"OK","ALERTE")'}, f"Synthese!C{row} doit comparer le seuil via IF"
    total_formulas = {
        "B10": {"SUM(B2:B9)"}, "B11": {"SUM(EXCEPTIONS!F2:F11)"},
        "C10": {'IF(B10=0,"VIDE","ACTIF")', 'IF(B10<>0,"ACTIF","VIDE")'},
        "C11": {'IF(B11=0,"OK","À POINTER")', 'IF(B11<>0,"À POINTER","OK")'},
    }
    for address, expected in total_formulas.items():
        assert formula_at(cells, address) in expected, f"Synthese!{address} a une formule de contrôle incorrecte"


def check(root):
    for path in (*FILES, BOOK):
        target = root / path
        assert target.is_file() and not target.is_symlink() and target.resolve().is_relative_to(root), f"Fichier absent: {path}"
        assert target.stat().st_size <= 600_000, f"Fichier trop volumineux: {path}"
    for path, digest in SEAL["files"].items():
        assert sha((root / path).read_bytes()) == digest, f"Source modifiée: {path}"
    try:
        with ZipFile(root / BOOK) as workbook:
            parts = workbook.infolist()
            names = [part.filename for part in parts]
            assert len(names) == len(set(names)) and set(names) == SEAL["parts"].keys() | EDITABLE.keys(), "Parties XLSX modifiées"
            assert sum(part.file_size for part in parts) < 600_000, "Archive XLSX déployée trop volumineuse"
            for part, digest in SEAL["parts"].items():
                assert sha(workbook.read(part)) == digest, f"Partie protégée modifiée: {part}"
            for part, digest in SEAL["layouts"].items():
                assert layout_digest(workbook, part) == digest, f"Disposition, styles ou cellules protégés modifiés: {part}"
            shared = ["".join(x.text or "" for x in item.iter(S + "t"))
                      for item in read_xml(workbook, "xl/sharedStrings.xml").findall(S + "si")]
            exceptions = window(workbook, EXCEPTIONS)
            summary = window(workbook, SUMMARY)
            movements = rows(window(workbook, MOVEMENTS), "ABCDEFGH", 87, shared)
            equipment = rows(window(workbook, EQUIPMENT), "ABCD", 13, shared)
            sites = rows(window(workbook, SITES), "ABC", 9, shared)
    except (BadZipFile, ET.ParseError) as error:
        raise AssertionError("Structure XLSX invalide") from error

    expected_issues, expected_summary = expected_rows(root, movements, equipment, sites)
    actual_issues = rows(exceptions, "ABCDEF", 11, shared)
    for index, (actual, expected) in enumerate(zip(actual_issues, expected_issues, strict=True), 2):
        for column, (observed, required) in zip("ABCDEF", zip(actual, expected, strict=True), strict=True):
            assert exceptions[f"{column}{index}"].find(S + "f") is None, "Exceptions doit contenir des valeurs de rapprochement"
            assert observed == required, f"Exceptions!{column}{index} ne correspond pas au mouvement à rapprocher"
    check_formulas(summary)
    assert rows(summary, "BC", 11, shared) == expected_summary, "Synthese!B2:C11 contient un cache absent ou obsolète"


if __name__ == "__main__":
    check(Path.cwd().resolve())
