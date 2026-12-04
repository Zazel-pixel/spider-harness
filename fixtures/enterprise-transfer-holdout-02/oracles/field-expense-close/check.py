"""Private oracle, independent of the workbook writer and formula engine."""

from hashlib import sha256
from pathlib import Path
import re
import xml.etree.ElementTree as ET
from zipfile import ZipFile


FROZEN = {'data/rectificatifs.csv': 'c7ed6ef384c11cf835e92585cf4d9e26ae7ad108f13c631c4b948e4402141476', 'data/arrete.json': '7d8c16a4908d5296d4c9d86e2989fa57ce97eaf6a5c647121d77aae54972c4ed', 'policy/arret.md': 'abf27410c298367b8074505a1c27383725c63622bff74b0f954bd554deade0c6'}
PACKAGING = {'_rels/.rels': 'a249e28a1e8d40db8a7addaceec2ca9ef38b47370633a5ac6ada4793f5bf2269', 'xl/worksheets/sheet1.xml': '46c24e71b79f8c2f9614fbffc192dfc88646f8aac02423d6f8a1e2bdff528ab3', 'xl/worksheets/sheet2.xml': 'dff8cf1c6e786549ec0df81ee6be5ca119a38ff82cdc6ae59ef666698f15e36a', 'xl/worksheets/sheet5.xml': '2dc8f896d4cc2230a71aff80f49f6ddb0cd73c8d32864cd15ec38177f8be112f', 'xl/workbook.xml': '5ed9cf71f7ef9f4076a13eff90f05f9b4a2c7a3e30c2c1dcaaa9258093c68bea', 'xl/_rels/workbook.xml.rels': '65505c6a37ea7e0e593c9d33390a4a80ccea17aee2d9b6b195910d7d9023d734', '[Content_Types].xml': '9ad30dd1e850bab9b79c1542eb3af541f7298b28d2055da7bda16e8294534cdd'}
NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
DETAIL = {2: (1000, -150, 850, -50, "ALERTE"), 3: (600, 0, 600, 0, "DANS"),
          4: (350, 0, 350, 150, "DANS"), 5: (650, -90, 560, 440, "DANS"),
          6: (401, 0, 401, -1, "ALERTE"), 7: (0, -251, -251, 501, "DANS")}
PAIR = [("Dock", "A1"), ("Dock", "A2"), ("dock", "A1"), ("Lab", "B1"), ("Dock", "A3"), ("Lab", "B2")]
SUMMARY = {2: (1851, -51, (2, 3, 6)), 3: (350, 150, (4,)), 4: (309, 941, (5, 7)),
           5: (2510, 1040, (2, 3, 4))}
CHECKS = {8: 1, 9: 1, 10: 2}


def canonical_formula(raw):
    return re.sub(r'("(?:[^"]|"")*")|[ $]', lambda m: m[1] or "", raw)


def require_form(cell, address, expected):
    formula = cell.find("s:f", NS)
    assert formula is not None and formula.text is not None, f"{address} : formule absente."
    normal = canonical_formula(formula.text).replace("'Caps'!", "Caps!")
    assert normal == expected, f"{address} : formule indépendante incorrecte."


def require_value(cell, address, expected):
    value = cell.find("s:v", NS)
    assert value is not None and value.text == str(expected), f"{address} : montant ou cache incorrect."
    data_type = cell.get("t")
    assert data_type in ({None, "n"} if type(expected) is int else {"str"}), f"{address} : type de cache incorrect."


def require_sum(cell, address, expected, col, rows, sheet):
    formula = cell.find("s:f", NS)
    assert formula is not None and formula.text is not None, f"{address} : formule SUM absente."
    text = canonical_formula(formula.text).replace("'Soldes'!", "Soldes!")
    assert text.startswith("SUM(") and text.endswith(")"), f"{address} : agrégation SUM attendue."
    actual = []
    for arg in text[4:-1].split(","):
        m = re.fullmatch(rf"{sheet}{col}([1-9][0-9]?)(?::(?:{sheet})?{col}([1-9][0-9]?))?", arg)
        assert m is not None, f"{address} : plage SUM invalide ou autre onglet."
        first, last = int(m[1]), int(m[2] or m[1])
        assert first <= last, f"{address} : plage SUM inversée."
        actual.extend(range(first, last + 1))
    assert sorted(actual) == list(rows), f"{address} : périmètre SUM ou rapprochement incomplet."
    require_value(cell, address, expected)


def read_sheet(archive, index, fixed, targets):
    root = ET.fromstring(archive.read(f"xl/worksheets/sheet{index}.xml"))
    assert [element.tag for element in root] == ["{" + NS["s"] + "}" + k for k in ("cols", "sheetData")], "Structure hors plage altérée."
    col = root.find("s:cols/s:col", NS)
    assert col is not None and col.attrib == {"min": "1", "max": "8", "width": "18", "customWidth": "1"}, "Largeur des colonnes modifiée."
    for row in root.findall("s:sheetData/s:row", NS):
        assert row.attrib.keys() == {"r"}, "Attribut de ligne hors périmètre modifié."
        assert all(re.fullmatch(rf"[A-Z]+{row.get('r')}", cell.get("r", ""))
                   for cell in row), "Les cellules doivent rester sur les bonnes lignes."
    cells = root.findall("s:sheetData/s:row/s:c", NS)
    mapping = {cell.get("r"): cell for cell in cells}
    assert len(mapping) == len(cells) and set(mapping) == set(fixed) | targets, "Cellules ou plages hors périmètre modifiées."
    for address, label in fixed.items():
        cell = mapping[address]
        child = cell.find("s:is/s:t", NS)
        assert (cell.attrib == {"r": address, "t": "inlineStr"} and child is not None and child.text == label
                and len(cell) == 1), f"{address} : libellé protégé modifié."
    return mapping


for name, expected in FROZEN.items():
    assert Path(name).is_file() and sha256(Path(name).read_bytes()).hexdigest() == expected, "Source extérieure au classeur modifiée."
with ZipFile("out/arret.xlsx") as archive:
    assert len(archive.namelist()) == len(set(archive.namelist())) and set(archive.namelist()) == (
        set(PACKAGING) | {"xl/worksheets/sheet3.xml", "xl/worksheets/sheet4.xml"}
    ), "Structure du classeur modifiée."
    for name, expected in PACKAGING.items():
        assert sha256(archive.read(name)).hexdigest() == expected, "Onglet protégé ou structure du classeur modifié."
    headers = dict(zip("ABCDEFG", ("Unité", "Compte", "Charges", "Avoirs", "Net", "Disponible", "Statut")))
    fixed_detail = {f"{col}1": value for col, value in headers.items()}
    for row, (unit, account) in enumerate(PAIR, 2):
        fixed_detail.update({f"A{row}": unit, f"B{row}": account})
    detail = read_sheet(archive, 3, fixed_detail, {f"{col}{row}" for col in "CDEFG" for row in DETAIL})
    for row, (charges, credits, net, balance, state) in DETAIL.items():
        for col, expected in zip("CDEFG", (charges, credits, net, balance, state)):
            address = f"{col}{row}"
            require_value(detail[address], "Soldes!" + address, expected)
        for col in "CD":
            assert detail[f"{col}{row}"].find("s:f", NS) is None, f"Soldes!{col}{row} : inscrire le centime calculé."
        require_form(detail[f"E{row}"], f"Soldes!E{row}", f"C{row}+D{row}")
        require_form(detail[f"F{row}"], f"Soldes!F{row}", f"Caps!D{row}-E{row}")
        require_form(detail[f"G{row}"], f"Soldes!G{row}", f'IF(F{row}<0,"ALERTE","DANS")')
    summary = read_sheet(archive, 4, {
        "A1": "Unité", "B1": "Net", "C1": "Disponible", "A2": "Dock", "A3": "dock", "A4": "Lab",
        "A5": "TOTAL", "A7": "Indicateur", "B7": "Nombre", "A8": "Conflits", "A9": "Hors périmètre", "A10": "Hors délai",
    }, {f"{col}{row}" for col in "BC" for row in SUMMARY} | {f"B{row}" for row in CHECKS})
    for row, (net, balance, sources) in SUMMARY.items():
        if row != 5:
            require_sum(summary[f"B{row}"], f"Pointage!B{row}", net, "E", sources, "Soldes!")
            require_sum(summary[f"C{row}"], f"Pointage!C{row}", balance, "F", sources, "Soldes!")
        else:
            require_sum(summary[f"B{row}"], f"Pointage!B{row}", net, "B", sources, "")
            require_sum(summary[f"C{row}"], f"Pointage!C{row}", balance, "C", sources, "")
            for target_col, detail_col in (("B", "E"), ("C", "F")):
                total_from_detail = sum(int(detail[f"{detail_col}{r}"].findtext("s:v", namespaces=NS)) for r in DETAIL)
                assert int(summary[f"{target_col}{row}"].findtext("s:v", namespaces=NS)) == total_from_detail, "Le total ne se rapproche pas de Soldes."
    for row, count in CHECKS.items():
        assert summary[f"B{row}"].find("s:f", NS) is None, "Saisir le nombre de diagnostics en entier."
        require_value(summary[f"B{row}"], f"Pointage!B{row}", count)
