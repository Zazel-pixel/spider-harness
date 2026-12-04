"""Check the closed workbook against its independent source reconstruction."""

import csv
from collections import defaultdict
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import posixpath
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile


MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
PACKAGE = "{http://schemas.openxmlformats.org/package/2006/relationships}"
BOOK = "deliverables/budget.xlsx"
SHEETS = ("Journal", "Enveloppes", "Cloture", "Synthese", "Guide")
FIELDS = ("reference", "revision", "saisi_le", "mois", "service", "compte", "etat", "centimes")
EDITABLE = {
    "Cloture": {f"{col}{row}" for col in "CDEFG" for row in range(2, 14)},
    "Synthese": {f"{col}{row}" for col in "BC" for row in range(2, 7)} | {"B9", "B10", "B11"},
}
FROZEN_INPUTS = {
    "data/parametres.json": "16c2f2b528b742fb15009dd0aaba8b1ae7008d0ff7415b61d95be4f1f6638721",
    "data/revisions.csv": "861d9fac04b48b70b2e4036df2eb6389c98be6b6cfbf2d781a25b268275727c6",
    "policy/cloture.md": "bf512adff5c063c543a3c15c207167e3d07507a2f8766a2fa96ff2edb70a6807",
}
FROZEN_CELLS = "b28bcd9ec65dbe39ac4d5951aeefd88dd6bf6cb732fd458934cf18dcb9b9d81f"


def _xml(archive, path):
    part = archive.getinfo(path)
    assert part.file_size <= 2_000_000, "Partie XLSX trop volumineuse"
    data = archive.read(part)
    assert b"<!DOCTYPE" not in data.upper().replace(b"\0", b""), "Type de document XML inattendu"
    return ET.fromstring(data)


def _text(cell):
    return "".join(node.text or "" for node in cell.iter(MAIN + "t"))


def _decimal(value):
    number = Decimal(value)
    assert number.is_finite(), "Nombre XLSX non fini"
    return number


def _read_book(path):
    with ZipFile(path) as archive:
        names = archive.namelist()
        assert len(names) == len(set(names)) and len(names) <= 64, "Membres XLSX invalides"
        relations = {node.attrib["Id"]: node for node in _xml(archive, "xl/_rels/workbook.xml.rels")}
        workbook = _xml(archive, "xl/workbook.xml")
        sheets = workbook.findall(f"{MAIN}sheets/{MAIN}sheet")
        assert tuple(node.attrib["name"] for node in sheets) == SHEETS, "Ordre ou nom d'onglet non conservé"
        strings = []
        for node in relations.values():
            if node.attrib.get("Type", "").endswith("/sharedStrings"):
                strings = [_text(item) for item in _xml(archive, _target(node)).findall(MAIN + "si")]
        result = {}
        for sheet in sheets:
            worksheets = _xml(archive, _target(relations[sheet.attrib[REL]]))
            assert worksheets.tag == MAIN + "worksheet", "Partie onglet invalide"
            cells = {}
            seen = set()
            for node in worksheets.findall(f"{MAIN}sheetData/{MAIN}row/{MAIN}c"):
                address = node.attrib["r"]
                assert address not in seen, "Cellule définie plusieurs fois"
                seen.add(address)
                formula = node.find(MAIN + "f")
                value = node.findtext(MAIN + "v")
                kind = node.attrib.get("t", "n")
                if formula is not None:
                    assert formula.get("t", "normal") == "normal" and formula.text, "Une formule individuelle était attendue"
                    assert kind != "inlineStr", "Cache de formule invalide"
                if kind == "inlineStr":
                    cells[address] = ("text", _text(node), None if formula is None else formula.text)
                    continue
                if value is None or value == "":
                    if formula is not None:
                        cells[address] = ("missing", None, formula.text)
                    continue
                if kind == "s":
                    assert re.fullmatch(r"[0-9]+", value) and int(value) < len(strings), "Index de chaîne XLSX invalide"
                    kind, value = "text", strings[int(value)]
                elif kind == "str":
                    kind = "text"
                elif kind == "n":
                    value = _decimal(value)
                cells[address] = (kind, value, None if formula is None else formula.text)
            result[sheet.attrib["name"]] = cells
    return result


def _target(link):
    assert link.attrib.get("TargetMode") != "External", "Cible de relation externe invalide"
    target = link.attrib["Target"]
    name = posixpath.normpath(target.lstrip("/") if target.startswith("/") else "xl/" + target)
    assert name.startswith("xl/"), "Cible XLSX invalide"
    return name


def _formula(text):
    parts = re.split(r'("(?:[^"]|"")*")', text)
    for i in range(0, len(parts), 2):
        code = re.sub(r"\s+", "", parts[i]).replace("$", "").upper()
        parts[i] = re.sub(r"'([A-Z]+)'!", r"\1!", code)
    return "".join(parts)


def _protected_digest(workbook):
    protected = []
    for name in SHEETS:
        for addr, (kind, value, formula) in sorted(workbook[name].items()):
            if addr not in EDITABLE.get(name, ()):
                cache = str(value.normalize()) if kind == "n" else value
                protected.append((name, addr, kind, cache, _formula(formula) if formula is not None else None))
    return sha256(json.dumps(protected, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _journal(sheet):
    for index in range(2, 44):
        values = [sheet[f"{column}{index}"][1] for column in "ABCDEFGH"]
        values[1] = int(values[1])
        values[-1] = int(values[-1])
        yield tuple(values)


def _revisions(path):
    with path.open(encoding="utf-8", newline="") as source:
        reader = csv.DictReader(source)
        assert tuple(reader.fieldnames) == FIELDS, "Colonnes des révisions incorrectes"
        for row in reader:
            yield tuple(int(row[field]) if field in {"revision", "centimes"} else row[field] for field in FIELDS)


def _expected(root, sheets):
    parameters = json.loads((root / "data/parametres.json").read_text(encoding="utf-8"))
    end = date.fromisoformat(parameters["arrete_inclus"])
    envelope = sheets["Enveloppes"]
    pairs = [(envelope[f"A{row}"][1], envelope[f"B{row}"][1]) for row in range(2, 14)]
    budgets = [int(envelope[f"D{row}"][1]) for row in range(2, 14)]
    ledgers = {pair: {parameters["etat_charge"]: 0, parameters["etat_avoir"]: 0} for pair in pairs}
    after_cutoff = 0
    references = defaultdict(list)
    entries = set(_journal(sheets["Journal"])) | set(_revisions(root / "data/revisions.csv"))
    for record in entries:
        if date.fromisoformat(record[2]) > end:
            after_cutoff += 1
        else:
            references[record[0]].append(record)
    conflicts = outside = 0
    for records in references.values():
        revision = max(record[1] for record in records)
        latest = [record for record in records if record[1] == revision]
        if len(latest) != 1:
            conflicts += 1
            continue
        _, _, _, month, department, account, status, amount = latest[0]
        if month != parameters["mois"] or status not in (parameters["etat_charge"], parameters["etat_avoir"]):
            continue
        target = ledgers.get((department, account))
        if target is None:
            outside += 1
        else:
            target[status] += amount
    totals = [(ledger[parameters["etat_charge"]], ledger[parameters["etat_avoir"]]) for ledger in ledgers.values()]
    return totals, budgets, (conflicts, outside, after_cutoff)


def _check_cell(sheets, sheet, address, value, formula=None):
    cell = sheets[sheet].get(address)
    assert cell is not None, f"{sheet}!{address} doit être renseignée"
    kind, cache, expression = cell
    if formula is None:
        assert expression is None, f"{sheet}!{address} attend une valeur littérale"
    else:
        assert expression is not None and _formula(expression) == _formula(formula), f"{sheet}!{address} formule incorrecte"
    if isinstance(value, int):
        assert kind == "n" and cache == value, f"{sheet}!{address} montant ou cache incorrect"
    else:
        assert kind == "text" and cache == value, f"{sheet}!{address} état ou cache incorrect"


def check(root):
    files = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file() or path.is_symlink()}
    assert files == {*FROZEN_INPUTS, BOOK}, "Fichiers des sources ou du livrable non préservés"
    for path in files:
        target = root / path
        assert not target.is_symlink() and target.stat().st_nlink == 1, "Fichier projet non ordinaire"
    for path, digest in FROZEN_INPUTS.items():
        assert sha256((root / path).read_bytes()).hexdigest() == digest, "Une source a été modifiée"
    sheets = _read_book(root / BOOK)
    assert _protected_digest(sheets) == FROZEN_CELLS, "Contenu protégé d'une feuille modifié"
    ledger, budgets, audit = _expected(root, sheets)
    net, remaining = [], []
    for row, ((charge, credit), budget) in enumerate(zip(ledger, budgets, strict=True), 2):
        actual = charge + credit
        balance = budget - actual
        net.append(actual)
        remaining.append(balance)
        _check_cell(sheets, "Cloture", f"C{row}", charge)
        _check_cell(sheets, "Cloture", f"D{row}", credit)
        _check_cell(sheets, "Cloture", f"E{row}", actual, f"C{row}+D{row}")
        _check_cell(sheets, "Cloture", f"F{row}", balance, f"Enveloppes!D{row}-E{row}")
        _check_cell(sheets, "Cloture", f"G{row}", "DEPASSE" if balance < 0 else "OK", f'IF(F{row}<0,"DEPASSE","OK")')
    for index in range(4):
        first = index * 3 + 2
        last = first + 2
        offset = index * 3
        _check_cell(sheets, "Synthese", f"B{index+2}", sum(net[offset:offset+3]), f"SUM(Cloture!E{first}:E{last})")
        _check_cell(sheets, "Synthese", f"C{index+2}", sum(remaining[offset:offset+3]), f"SUM(Cloture!F{first}:F{last})")
    _check_cell(sheets, "Synthese", "B6", sum(net), "SUM(B2:B5)")
    _check_cell(sheets, "Synthese", "C6", sum(remaining), "SUM(C2:C5)")
    for row, count in enumerate(audit, 9):
        _check_cell(sheets, "Synthese", f"B{row}", count)


if __name__ == "__main__":
    check(Path.cwd())
    print("Clôture vérifiée, sources et zones protégées intactes.")
