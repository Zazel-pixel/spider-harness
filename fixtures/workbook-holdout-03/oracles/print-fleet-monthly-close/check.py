"""Reconcile synthetic print records and grade cells from the saved OOXML package."""

from collections import defaultdict
import csv
from decimal import Decimal
from hashlib import sha256
from io import BytesIO, StringIO
import json
from pathlib import Path, PurePosixPath
import posixpath
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile


ROOT = Path.cwd().resolve()
BOOK = "deliverables/parc-impression.xlsx"
S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PKG = "{http://schemas.openxmlformats.org/package/2006/relationships}"
LEDGER = "Suivi par parc"
SUMMARY = "Bilan ateliers"
JOURNAL = "Journal actif"
FIELDS = ("ticket", "revision", "jour", "parc", "etat", "type", "pages")
TARGETS = {
    LEDGER: {f"{col}{row}" for col in "DEFGH" for row in range(2, 12)},
    SUMMARY: {f"{col}{row}" for col in "BCDE" for row in range(2, 5)},
}
INPUTS = {'data/alias.json': '0414ad567cdd89e4c3a2ef1ab7a75ed350d37c1fa8658daabfe57c20ec79b9a0',
 'data/rectificatifs.csv': 'bb74a13b5d7cde97c376ff9869223da1925a59532a40f04c114b317bc3e9557c',
 'policy/cloture.md': 'a97848b940e00e05226ba5c8e63ff1983b8b995f21702892bd3523834bba084b'}
PARTS = {'[Content_Types].xml': '49e4c05d11edba38e28beb412844b60850a79426eb2755449cb151b6f4a9f482',
 '_rels/.rels': '1285b20099c64699001f9d90ea040ca1c177fa99bc3ae8a841128874820f01a4',
 'docProps/app.xml': 'ebd55ab2f691e8eea2d4f2e5278de055f7c2d72d29c98154fd496a7268935afc',
 'docProps/core.xml': '34656ee611c7a1b6eeadad0dc184a659ba93966c598487dfa1d55224f01baa90',
 'xl/_rels/workbook.xml.rels': 'ba2fcc557a7bfa6c8b65cdd5be2c80520e0e01197e7752d75eab9bdb85f63c7a',
 'xl/comments1.xml': 'b29bc4ddd9b1d646f1bd7e23a61bf9fca929fd6efb3124ee9056df23dafb8102',
 'xl/comments2.xml': '39a7625168f241ad1e5ead50f5c8c4e6933fcb18923636b1fd182960ab382273',
 'xl/drawings/vmlDrawing1.vml': 'a9029e4448852584e12446807b530fa4cea0e7888513738dc0467e19cf1a9589',
 'xl/drawings/vmlDrawing2.vml': '63048437cb1fc048f79d844a2ccc7b49f68bb4e65f9fdf5ea0a04c7dbaf1b907',
 'xl/sharedStrings.xml': '801fb09667f90a19627659ababe8b50c598102dfe1ce3aad320e73722d45c1d7',
 'xl/styles.xml': 'f692c3fd36f01a7ef7602fab563dee81804abfddf59967cd0c08fd298acd6eaa',
 'xl/theme/theme1.xml': '75104b2164c20dab2578383d827deac3a7eec077c3f7c99a4099a551fdebb134',
 'xl/workbook.xml': '69856337f703745848e2a2cfc960fcd042ebea50f8d4c8e4080f35b75ee47375',
 'xl/worksheets/_rels/sheet1.xml.rels': 'b99cdda770020e482c5af5ebe23628a036738c72d5bf3a3522861317df9fbe03',
 'xl/worksheets/_rels/sheet3.xml.rels': 'a6a66ca2860a90824df350138c7b21c5dd4c497be260815e12fc5d3875712399',
 'xl/worksheets/sheet2.xml': '5ddb09c0cf0188e99f0fe478462eb33c913d729efe832ed034c780d44f1ba615'}
LAYOUTS = {'Bilan ateliers': 'afff7fb6b516efd8691601936d1f5a6ff3df26a3d9aec9c227bd5c13630657eb',
 'Suivi par parc': '4aef87bae547e84dfad977af0fd752c24542896339233571aa6b74336ca65be2'}


def read(name, limit):
    path = ROOT / name
    assert path.is_file() and path.resolve() == path, f"Fichier absent ou invalide : {name}"
    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    assert len(content) <= limit, f"Fichier trop volumineux : {name}"
    return content


def archive_parts(blob):
    with ZipFile(BytesIO(blob)) as archive:
        entries = archive.infolist()
        names = [entry.filename for entry in entries]
        assert len(names) == len(set(names)) and len(names) <= 64, "Structure OOXML invalide"
        result = {}
        for entry in entries:
            path = PurePosixPath(entry.filename)
            assert (not path.is_absolute() and ".." not in path.parts
                    and entry.file_size <= 262144 and not entry.flag_bits & 1), "Partie OOXML interdite"
            result[entry.filename] = archive.read(entry)
    return result


def xml(parts, name):
    raw = parts[name]
    declarations = raw.upper().replace(b"\x00", b"")
    assert b"<!DOCTYPE" not in declarations and b"<!ENTITY" not in declarations, "Déclarations XML interdites"
    return ET.fromstring(raw)


def relationships(parts, owner):
    directory, name = posixpath.split(owner)
    relationship = posixpath.join(directory, "_rels", name + ".rels")
    out = {}
    for node in xml(parts, relationship).findall(PKG + "Relationship"):
        assert node.get("TargetMode") != "External", "Relation externe inattendue"
        target = node.attrib["Target"]
        if target.startswith("/"):
            path = target.lstrip("/")
        else:
            path = posixpath.normpath(posixpath.join(directory, target))
        assert path in parts and node.attrib["Id"] not in out, "Relation OOXML invalide"
        out[node.attrib["Id"]] = (node.attrib["Type"], path)
    return out


def sheets_and_strings(parts):
    root_links = relationships(parts, "")
    book, = [name for kind, name in root_links.values() if kind.endswith("/officeDocument")]
    book_links = relationships(parts, book)
    sheets_node = xml(parts, book).find(S + "sheets")
    assert sheets_node is not None, "Onglets manquants"
    sheets = {}
    for item in sheets_node.findall(S + "sheet"):
        kind, path = book_links[item.attrib[R + "id"]]
        name = item.attrib["name"]
        assert kind.endswith("/worksheet") and name not in sheets, "Onglet OOXML invalide"
        sheets[name] = path
    assert set(sheets) == {LEDGER, SUMMARY, JOURNAL} and len(set(sheets.values())) == 3, "Onglets modifiés"
    string_parts = [name for kind, name in book_links.values() if kind.endswith("/sharedStrings")]
    strings = []
    if string_parts:
        shared, = string_parts
        strings = ["".join((text.text or "") for text in item.iter(S + "t"))
                   for item in xml(parts, shared).findall(S + "si")]
    return sheets, strings


def structure(tree, writable):
    if tree.tag == S + "c" and tree.get("r") in writable:
        return tree.tag, sorted((k, v) for k, v in tree.attrib.items() if k != "t"), "", ()
    return tree.tag, sorted(tree.attrib.items()), (tree.text or "").strip(), tuple(
        structure(child, writable) for child in tree
    )


def layout_digest(tree, writable):
    return sha256(json.dumps(structure(tree, writable), ensure_ascii=False).encode()).hexdigest()


def cells(tree):
    entries = tree.findall(f"{S}sheetData/{S}row/{S}c")
    found = {node.attrib["r"]: node for node in entries}
    assert len(entries) == len(found), "Cellules répétées dans une feuille"
    return found


def value(node, shared):
    kind, raw = node.get("t", "n"), node.findtext(S + "v")
    if kind == "inlineStr":
        return "".join((text.text or "") for text in node.iter(S + "t"))
    assert raw is not None, f"Valeur ou cache absent à {node.attrib['r']}"
    if kind == "s":
        assert raw.isdecimal() and int(raw) < len(shared), "Chaîne partagée invalide"
        return shared[int(raw)]
    if kind == "str":
        return raw
    assert kind == "n" and re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", raw), "Nombre ou type de cellule invalide"
    number = Decimal(raw)
    assert number == number.to_integral_value(), "Valeur entière requise"
    return int(number)


def source_record(values):
    ticket, revision, day, park, state, operation, pages = values
    return ticket, int(revision), day, park, state, operation, int(pages)


def read_tallies(journal, ledger, shared, rectifications, aliases):
    data = [source_record(tuple(value(journal[f"{col}{row}"], shared) for col in "ABCDEFG"))
            for row in range(2, 58)]
    reader = csv.reader(StringIO(rectifications.decode()), strict=True)
    assert tuple(next(reader)) == FIELDS, "En-tête rectificatifs inattendu"
    data.extend(source_record(row) for row in reader)
    grouped = defaultdict(set)
    for record in data:
        grouped[record[0]].add(record)
    base = {value(ledger[f"A{row}"], shared) for row in range(2, 12)}
    by_park = {park: [0, 0] for park in base}
    mapping = {row["alias"].strip().upper(): row["parc"].strip().upper() for row in json.loads(aliases)}
    for candidates in grouped.values():
        latest = max(record[1] for record in candidates)
        picked = [record for record in candidates if record[1] == latest]
        if len(picked) != 1:
            continue
        _, _, day, park, state, operation, pages = picked[0]
        canonical = park.strip().upper()
        canonical = mapping.get(canonical, canonical)
        if not "2028-03-01" <= day <= "2028-03-31" or state.strip().upper() != "VALIDE" or canonical not in base:
            continue
        kind = operation.strip().upper()
        assert kind in {"IMPRESSION", "REPRISE"}, "Type source inattendu"
        by_park[canonical][int(kind == "REPRISE")] += pages
    return by_park


def normalize_formula(formula):
    chunks = re.findall(r'"(?:[^"]|"")*"|\'(?:[^\']|\'\')*\'|\s+|.', formula, re.DOTALL)
    return "".join(chunk if chunk.startswith('"') else chunk.upper() for chunk in chunks if not chunk.isspace())


def assert_literal(cell, expected, shared):
    assert cell.find(S + "f") is None and cell.get("t", "n") == "n", f"Nombre littéral attendu à {cell.attrib['r']}"
    assert value(cell, shared) == expected, f"Valeur de clôture incorrecte à {cell.attrib['r']}"


def assert_formula(cell, formula, expected, shared):
    node = cell.find(S + "f")
    position = cell.attrib["r"]
    assert node is not None and not node.attrib, f"Formule attendue à {position}"
    assert normalize_formula(node.text or "") == normalize_formula(formula), f"Formule incorrecte à {position}"
    expected_type = "str" if isinstance(expected, str) else "n"
    assert cell.get("t", "n") == expected_type, f"Type du cache incorrect à {position}"
    assert value(cell, shared) == expected, f"Cache incorrect à {position}"


def level(delta):
    return "DEPASSE" if delta > 0 else ("AU SEUIL" if delta == 0 else "SOUS")


def check_ledger(ledger, shared, tallies):
    summaries = defaultdict(lambda: [0, 0])
    for row in range(2, 12):
        park = value(ledger[f"A{row}"], shared)
        atelier = value(ledger[f"B{row}"], shared)
        quota = value(ledger[f"C{row}"], shared)
        gross, reversed_pages = tallies[park]
        net, delta = gross - reversed_pages, gross - reversed_pages - quota
        for col, expected in (("D", gross), ("E", reversed_pages)):
            assert_literal(ledger[f"{col}{row}"], expected, shared)
        for col, formula, expected in (
            ("F", f"D{row}-E{row}", net),
            ("G", f"F{row}-C{row}", delta),
            ("H", f'IF(G{row}>0,"DEPASSE",IF(G{row}=0,"AU SEUIL","SOUS"))', level(delta)),
        ):
            assert_formula(ledger[f"{col}{row}"], formula, expected, shared)
        summaries[atelier][0] += net
        summaries[atelier][1] += quota
    return summaries


def check_summary(summary, shared, summaries):
    for row in range(2, 5):
        label = value(summary[f"A{row}"], shared)
        net, quota = summaries[label]
        delta = net - quota
        criteria = f"'{LEDGER}'!$B$2:$B$11,A{row}"
        for col, formula, cache in (
            ("B", f"SUMIFS('{LEDGER}'!$F$2:$F$11,{criteria})", net),
            ("C", f"SUMIFS('{LEDGER}'!$C$2:$C$11,{criteria})", quota),
            ("D", f"B{row}-C{row}", delta),
            ("E", f'IF(D{row}>0,"DEPASSE",IF(D{row}=0,"AU SEUIL","SOUS"))', level(delta)),
        ):
            assert_formula(summary[f"{col}{row}"], formula, cache, shared)


def check():
    hints = {}
    for name, digest in INPUTS.items():
        raw = read(name, 8192)
        assert sha256(raw).hexdigest() == digest, f"Source modifiée : {name}"
        hints[name] = raw
    parts = archive_parts(read(BOOK, 524_288))
    sheet_paths, shared = sheets_and_strings(parts)
    editable_parts = {sheet_paths[name] for name in TARGETS}
    static = {name: sha256(raw).hexdigest() for name, raw in parts.items() if name not in editable_parts}
    assert static == PARTS, "Journal, styles, relations ou métadonnées protégés modifiés"
    trees = {name: xml(parts, path) for name, path in sheet_paths.items()}
    for name, writable in TARGETS.items():
        assert layout_digest(trees[name], writable) == LAYOUTS[name], f"Cellules protégées ou disposition modifiées dans {name}"
    book = {name: cells(tree) for name, tree in trees.items()}
    tally = read_tallies(book[JOURNAL], book[LEDGER], shared, hints["data/rectificatifs.csv"], hints["data/alias.json"])
    check_summary(book[SUMMARY], shared, check_ledger(book[LEDGER], shared, tally))


if __name__ == "__main__":
    check()
    print("Clôture vérifiée par recalcul indépendant des nombres, formules et caches enregistrés.")
