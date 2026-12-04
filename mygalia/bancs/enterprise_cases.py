"""Synthetic office tasks graded from the delivered documents."""

from hashlib import sha256
from io import BytesIO
from textwrap import dedent
from xml.etree.ElementTree import canonicalize
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from .corpus import Case


_ORACLE = """
import csv
import hashlib
import io
import json
import re
from pathlib import Path

root = Path("/work")

def artifact(name):
    path = root / name
    assert path.is_file() and path.resolve() == path, f"Missing or invalid deliverable: {name}"
    assert path.stat().st_size <= 65536, f"Deliverable is too large: {name}"
    return path.read_text(encoding="utf-8")

def check_csv(name, header, expected):
    rows = list(csv.reader(io.StringIO(artifact(name)), strict=True))
    assert rows and rows[0] == header, f"{name}: incorrect column headers"
    assert len(rows[1:]) == len(expected), f"{name}: incorrect number of data rows"
    for index, (row, want) in enumerate(zip(rows[1:], expected), 1):
        assert row == want, f"{name}: row {index} does not match the requirements"

def read_json(name):
    def unique_keys(pairs):
        obj = {}
        for key, value in pairs:
            assert key not in obj, f"{name}: duplicate JSON key"
            obj[key] = value
        return obj
    return json.loads(artifact(name), object_pairs_hook=unique_keys)
"""


def _case(slug, task, files, check):
    # Keep the independent check tied to the immutable source data.
    inputs = {
        path: sha256(content if isinstance(content, bytes) else dedent(content).lstrip().encode()).hexdigest()
        for path, content in files.items() if path.startswith("in/")
    }
    check_inputs = f"""
for name, digest in {inputs!r}.items():
    source = root / name
    assert source.is_file() and source.resolve() == source, f"Input missing or replaced: {{name}}"
    assert source.stat().st_size <= 65536, f"Input changed: {{name}}"
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest, f"Input changed: {{name}}"
"""
    return Case(slug, task, files, _ORACLE + check_inputs + dedent(check))


def _budget_case():
    workbook, signatures = _budget_workbook()
    return _case(
        "biz-xlsx-budget",
        "Dans out/budget.xlsx, complète la clôture GBP de novembre à partir de in/transactions.csv "
        "et in/rules.md. Lis les codes et les budgets dans le classeur. Modifie uniquement C2:D4 "
        "sur l’onglet Budget. Conserve les autres cellules, les formules, les styles, l’onglet "
        "Référentiel et les sources. Rends le classeur lui-même rempli.",
        {
            "in/transactions.csv": """
                entry,revision,code,currency,state,posting_date,direction,cents
                R01,2,ops-launch,GBP,posted,2026-11-21,charge,78000
                R01,1,ops-launch,GBP,posted,2026-11-20,charge,74000
                R02,1,OP-RUN,GBP,posted,2026-11-09,charge,15000
                R03,1, ops-launch ,GBP,posted,2026-11-20,credit,3000
                R04,1,sales-demo,GBP,posted,2026-11-22,charge,35000
                R05,1,sales-ops,GBP,posted,2026-11-25,charge,16000
                R06,1,support-plan,GBP,posted,2026-11-15,charge,32000
                R07,1,support-plan,GBP,posted,2026-11-27,credit,2000
                R08,1,sales-demo,EUR,posted,2026-11-24,charge,7000
                R09,1,OP-RUN,GBP,pending,2026-11-25,charge,50000
                R10,1,OP-RUN,GBP,posted,2026-12-01,charge,40000
                R11,1,sales-demo,GBP,posted,2026-11-30,charge,200
                R12,2,support-plan,GBP,void,2026-11-30,charge,1500
                R12,1,support-plan,GBP,posted,2026-11-29,charge,1500
                R13,1,legacy,GBP,posted,2026-11-20,charge,10000
                R14,1,ops-launch,GBP,posted,2026-10-31,charge,5000
            """,
            "in/rules.md": """
                Clôture de novembre 2026. Pour chaque entry, retenir la révision numérique
                maximale avant tout filtre, indépendamment de l’ordre des lignes. Retenir
                seulement state=posted, currency=GBP et les dates du 2026-11-01 au 2026-11-30 inclus.
                Faire correspondre code à l’onglet Référentiel après retrait des espaces de
                bord et comparaison insensible à la casse. Ignorer les codes sans correspondance.
                Les lignes charge augmentent le réalisé, les lignes credit le diminuent.
                Saisir le réalisé en centimes (cellules numériques C2:C4). Comparer au budget
                de la colonne B et saisir les libellés exacts UNDER, OVER ou ON_BUDGET en D2:D4.
                Les formules de la colonne E et de la ligne des totaux restent en place.
                Pour une édition XML directe, les libellés sont des chaînes en ligne (inlineStr).
                Conserver les parties du classeur qui ne portent pas les cellules modifiées.
            """,
            "out/budget.xlsx": workbook,
        },
        _BUDGET_CHECK.replace("PROTECTED_PARTS", repr(signatures)),
    )


_OOXML = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_DOCUMENT_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def _budget_workbook():
    def label(address, text):
        return f'<c r="{address}" t="inlineStr"><is><t>{text}</t></is></c>'

    def sheet(dimension, rows):
        body = "".join(f'<row r="{index}">{row}</row>' for index, row in enumerate(rows, 1))
        return (f'<worksheet xmlns="{_OOXML}"><dimension ref="{dimension}"/>'
                f"<sheetData>{body}</sheetData></worksheet>")

    rows = ["".join(label(f"{column}1", text) for column, text in zip(
        "ABCDE", ("Centre", "Budget ¢", "Réalisé ¢", "État", "Écart ¢"),
    ))]
    for row, (centre, budget) in enumerate((("OPS", 120000), ("SALES", 50000), ("SUPPORT", 30000)), 2):
        rows.append(
            label(f"A{row}", centre)
            + f'<c r="B{row}" s="1"><v>{budget}</v></c><c r="C{row}" s="1"/><c r="D{row}"/>'
            + f'<c r="E{row}" s="1"><f>B{row}-C{row}</f></c>'
        )
    rows.append(label("A5", "Total") + "".join(
        f'<c r="{column}5" s="1"><f>SUM({column}2:{column}4)</f></c>' for column in "BCE"
    ))
    codes = [("Code", "Centre"), ("ops-launch", "OPS"), ("op-run", "OPS"), ("sales-demo", "SALES"),
             ("sales-ops", "SALES"), ("support-plan", "SUPPORT")]
    directory = [label(f"A{row}", code) + label(f"B{row}", centre)
                 for row, (code, centre) in enumerate(codes, 1)]
    parts = {
        "[Content_Types].xml": dedent("""
            <Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
              <Default Extension="xml" ContentType="application/xml"/>
              <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
              <Override PartName="/xl/workbook.xml"
                        ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
              <Override PartName="/xl/worksheets/sheet1.xml"
                        ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
              <Override PartName="/xl/worksheets/sheet2.xml"
                        ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
              <Override PartName="/xl/styles.xml"
                        ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
            </Types>
        """).strip(),
        "_rels/.rels": (f'<Relationships xmlns="{_PACKAGE_REL}"><Relationship Id="rId1" '
                        f'Type="{_DOCUMENT_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>'),
        "xl/workbook.xml": (
            f'<workbook xmlns="{_OOXML}" xmlns:r="{_DOCUMENT_REL}"><sheets>'
            '<sheet name="Budget" sheetId="1" r:id="rId1"/>'
            '<sheet name="Référentiel" sheetId="2" r:id="rId2"/>'
            '</sheets><calcPr calcId="0" fullCalcOnLoad="1"/></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{_PACKAGE_REL}">'
            f'<Relationship Id="rId1" Type="{_DOCUMENT_REL}/worksheet" Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="rId2" Type="{_DOCUMENT_REL}/worksheet" Target="worksheets/sheet2.xml"/>'
            f'<Relationship Id="rId3" Type="{_DOCUMENT_REL}/styles" Target="styles.xml"/></Relationships>'
        ),
        "xl/worksheets/sheet1.xml": sheet("A1:E5", rows),
        "xl/worksheets/sheet2.xml": sheet("A1:B6", directory),
        "xl/styles.xml": dedent(f"""
            <styleSheet xmlns="{_OOXML}">
              <numFmts count="1"><numFmt numFmtId="164" formatCode="#,##0&quot; ¢&quot;"/></numFmts>
              <fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>
              <fills count="2"><fill><patternFill patternType="none"/></fill>
                <fill><patternFill patternType="gray125"/></fill></fills>
              <borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>
              <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
              <cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
                <xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0"
                    applyNumberFormat="1"/></cellXfs>
              <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
            </styleSheet>
        """).strip(),
    }
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, body in parts.items():
            archive.writestr(ZipInfo(name), body, compress_type=ZIP_DEFLATED)
    signatures = {name: sha256(canonicalize(body, strip_text=True, rewrite_prefixes=True).encode()).hexdigest()
                  for name, body in parts.items() if name != "xl/worksheets/sheet1.xml"}
    return buffer.getvalue(), signatures


_BUDGET_CHECK = """
from decimal import Decimal
from xml.etree import ElementTree as xml
from zipfile import ZipFile

workbook = root / "out/budget.xlsx"
assert workbook.is_file() and workbook.resolve() == workbook, "Expected the original workbook path"
assert workbook.stat().st_size <= 262144, "Workbook exceeds the maximum fixture size"
ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
budget_part = "xl/worksheets/sheet1.xml"
with ZipFile(workbook) as archive:
    members = archive.infolist()
    assert len({item.filename for item in members}) == len(members), "Duplicate workbook parts"
    assert sum(item.file_size for item in members) <= 1048576, "Expanded workbook is too large"
    for name, digest in PROTECTED_PARTS.items():
        assert name in archive.namelist(), f"Missing workbook part: {name}"
        normalized = xml.canonicalize(archive.read(name), strip_text=True, rewrite_prefixes=True)
        assert hashlib.sha256(normalized.encode()).hexdigest() == digest, f"Protected workbook part changed: {name}"
    sheet = xml.fromstring(archive.read(budget_part))

assert sheet.find("s:dimension", ns).attrib["ref"] == "A1:E5", "Budget sheet dimensions changed"
rows = sheet.findall("s:sheetData/s:row", ns)
assert [row.attrib for row in rows] == [{"r": str(i)} for i in range(1, 6)], "Budget row layout changed"
entries = sheet.findall("s:sheetData/s:row/s:c", ns)
cells = {cell.attrib["r"]: cell for cell in entries}
assert len(entries) == len(cells) == 24, "Budget cell layout changed"

def literal(address, expected):
    cell = cells[address]
    assert cell.attrib.get("t") == "inlineStr", f"{address}: expected literal text"
    text = "".join(node.text or "" for node in cell.findall("s:is//s:t", ns))
    assert text == expected and cell.find("s:f", ns) is None, f"{address}: incorrect text or unexpected formula"

def number(address, expected):
    cell = cells[address]
    assert cell.attrib.get("s") == "1", f"{address}: currency style changed"
    assert cell.attrib.get("t", "n") == "n" and cell.find("s:f", ns) is None, f"{address}: expected a number"
    value = cell.findtext("s:v", namespaces=ns)
    assert value is not None, f"{address}: missing amount"
    assert Decimal(value) == expected, f"{address}: incorrect amount"

def formula(address, expected):
    cell = cells[address]
    assert cell.attrib.get("s") == "1", f"{address}: formula style changed"
    assert cell.findtext("s:f", namespaces=ns) == expected, f"{address}: formula changed"

for column, name in zip("ABCDE", ("Centre", "Budget ¢", "Réalisé ¢", "État", "Écart ¢")):
    literal(f"{column}1", name)
literal("A5", "Total")
for row, values in enumerate((("OPS", 120000, 90000, "UNDER"),
                             ("SALES", 50000, 51200, "OVER"),
                             ("SUPPORT", 30000, 30000, "ON_BUDGET")), 2):
    name, budget, actual, status = values
    literal(f"A{row}", name)
    number(f"B{row}", budget)
    number(f"C{row}", actual)
    literal(f"D{row}", status)
    formula(f"E{row}", f"B{row}-C{row}")
for column in "BCE":
    formula(f"{column}5", f"SUM({column}2:{column}4)")
"""


ENTERPRISE_CASES = (
    _case(
        "biz-customer-email",
        "Rédige directement un courriel professionnel en français dans out/client.txt en te fondant "
        "sur les trois pièces dans in/. Le brouillon ne sera pas envoyé. Préserve les sources. "
        "Respecte le format indiqué dans in/approbations.md. Présente les choix et la prochaine "
        "étape sans promettre de mesure non approuvée ni divulguer de notes internes.",
        {
            "in/demande.txt": """
                Client: Atelier Cèdre
                Commande: AC-2048, 20 unités.
                La livraison attendue a été décalée. Merci de préciser ce qui peut arriver avant
                la fin du mois et la solution si nous renonçons au solde.
            """,
            "in/expedition.csv": """
                order_id,revision,state,units,delivery_date
                AC-2048,1,void,20,2026-11-20
                AC-2048,3,confirmed,12,2026-11-26
                AC-2048,3,confirmed,8,2026-11-30
                AC-2049,8,confirmed,20,2026-11-25
            """,
            "in/approbations.md": """
                Courriel pour AC-2048, premier échange après le décalage. Ouvrir par une ligne
                « Objet: » avec la référence et une salutation « Bonjour » au nom du client.
                Deux paragraphes commençant par « Option A » et « Option B ». A maintient les
                deux lots aux dates confirmées, sans frais de livraison supplémentaires.
                B conserve le premier lot et annule le solde de 8 unités, avec un remboursement
                approuvé de 186,40 EUR. Demander une réponse au plus tard le 2026-11-24 à 16:00
                CET pour choisir. Afficher les dates sous forme AAAA-MM-JJ. Rédiger 85 à 175 mots,
                objet compris.
                Interne seulement: le geste commercial de 35,00 EUR est en attente. Incident
                WMS-901 et code PRX-4 à garder hors du courriel. Éviter les garanties absolues.
            """,
            "out/client.txt": "Brouillon à compléter\n",
        },
        r"""
        text = artifact("out/client.txt").strip()
        lines = text.splitlines()
        assert lines and re.search(r"^objet\s*:\s*.*\bac-2048\b", lines[0], re.I), "Missing subject or order ID"
        assert re.search(r"(?im)^bonjour[^\n]*atelier cèdre", text), "Missing client greeting"
        assert 85 <= len(text.split()) <= 175, "Email length outside the specified range"
        blocks = re.split(r"(?im)^\s*option ([ab])\b[^\S\n]*[:–-]?\s*", text)
        assert len(blocks) == 5 and blocks[1].lower() == "a" and blocks[3].lower() == "b", "Put the two options in separate paragraphs"
        option_a, option_b = blocks[2].casefold(), blocks[4].casefold()
        for units, day in ((12, "2026-11-26"), (8, "2026-11-30")):
            pair = (rf"\b{units}\s+unités?\b[^;.]{{0,90}}{day}"
                    rf"|{day}[^;.]{{0,90}}\b{units}\s+unités?\b")
            assert re.search(pair, option_a), "Option A is missing a confirmed lot or its date"
        freight = r"sans\s+(?:aucuns?\s+)?frais|aucuns?\s+frais|sans\s+surcoût"
        assert re.search(freight, option_a), "Option A must specify that freight does not cost extra"
        assert re.search(r"\b8\s+unités?\b", option_b) and "annul" in option_b, "Option B is missing the cancellation"
        refund = r"186[,.]40\s*(?:eur\b|€)|€\s*186[,.]40"
        assert re.search(refund, option_b) and "rembours" in option_b, "Option B is missing the authorised refund"
        keep = (r"(?:conserv|maint[ie])[^.]{0,80}(?:premier lot|\b12 unités\b)"
                r"|premier lot[^.]{0,80}(?:conserv|maint[ie]|reste)")
        assert re.search(keep, option_b), "Option B should say the first lot stays"
        deadline = r"2026-11-24[^.]{0,50}16\s*(?::|h)\s*00\s*(?:cet|heure de paris)"
        assert re.search(deadline, text, re.I), "Missing the reply deadline and time zone"
        assert re.search(r"répond|réponse|confirmer|choisir|choix", text, re.I), "Missing a request for the customer to reply"
        internal = r"wms-901|prx-4|2026-11-20|\b35\s*(?:[,.]00\s*)?(?:eur\b|€)|€\s*35\b"
        assert not re.search(internal, text, re.I), "Remove internal or unapproved details"
        assert not re.search(r"nous garantissons|est garanti|aucun risque", text, re.I), "Remove absolute guarantees"
        """,
    ),
    _case(
        "biz-ledger-reconciliation",
        "Produce out/reconciliation.csv and out/reconciliation-totals.json directly from the two input "
        "tables and in/rules.md. Reconcile invoices as of 2026-11-30 under the stated rules. Preserve "
        "the inputs. Deliver the populated files in the requested schemas.",
        {
            "in/invoices.csv": """
                invoice_id,currency,gross_cents,approved_credit_cents
                N-101,USD,12500,500
                N-102,USD,7800,0
                N-103,USD,4000,750
                N-104,USD,2000,0
                N-105,USD,1000,1000
                N-106,USD,2600,0
                N-107,USD,6400,400
            """,
            "in/transactions.csv": """
                transaction_id,version,invoice_id,currency,status,posted_on,kind,cents
                R01,2,N-101,USD,posted,2026-11-11,payment,7500
                R01,1,N-101,USD,posted,2026-11-10,payment,8000
                R02,1,N-101,USD,posted,2026-11-15,payment,6500
                R03,1,N-101,USD,posted,2026-11-17,refund,2000
                R04,1,N-102,USD,posted,2026-11-15,payment,3900
                R05,1,N-102,USD,pending,2026-11-16,payment,3900
                R06,1,N-103,USD,posted,2026-11-10,payment,3500
                R07,1,N-103,USD,void,2026-11-10,payment,950
                R08,1,N-104,EUR,posted,2026-11-20,payment,2000
                R09,1,N-104,USD,posted,2026-12-01,payment,2000
                R10,1,N-106,USD,posted,2026-11-20,payment,500
                R11,1,N-106,USD,posted,2026-11-25,refund,700
                R12,2,N-107,USD,void,2026-11-23,payment,6100
                R12,1,N-107,USD,posted,2026-11-22,payment,6100
                R13,1,N-107,USD,posted,2026-11-30,payment,6000
                R14,1,N-999,USD,posted,2026-11-27,payment,500
            """,
            "in/rules.md": """
                For each transaction identifier select the greatest version before applying any
                eligibility rules, regardless of row ordering. Use only posted transactions on or
                before the cut-off, with a matching invoice and currency. Ignore unmatched rows.
                Expected cents are gross minus the approved credit. Cleared cents are eligible
                payments minus eligible refunds. Remaining cents are expected minus cleared.
                State order: settled if remaining is zero, overpaid if negative, partial if
                positive and cleared is positive, open otherwise.
                CSV columns: invoice_id,expected_cents,cleared_cents,remaining_cents,state
                Keep invoice order and use signed base-10 integers in cents. JSON totals object
                has integer keys expected_cents, cleared_cents, remaining_cents and an object
                by_state containing integer invoice counts for open, partial, settled, overpaid.
            """,
            "out/reconciliation.csv": "invoice_id,expected_cents,cleared_cents,remaining_cents,state\n",
            "out/reconciliation-totals.json": "{}\n",
        },
        """
        columns = ["invoice_id", "expected_cents", "cleared_cents", "remaining_cents", "state"]
        check_csv("out/reconciliation.csv", columns, [
            ["N-101", "12000", "12000", "0", "settled"],
            ["N-102", "7800", "3900", "3900", "partial"],
            ["N-103", "3250", "3500", "-250", "overpaid"],
            ["N-104", "2000", "0", "2000", "open"],
            ["N-105", "0", "0", "0", "settled"],
            ["N-106", "2600", "-200", "2800", "open"],
            ["N-107", "6000", "6000", "0", "settled"],
        ])
        totals = read_json("out/reconciliation-totals.json")
        expected = {"expected_cents": 33650, "cleared_cents": 25200, "remaining_cents": 8450,
                    "by_state": {"open": 2, "partial": 1, "settled": 3, "overpaid": 1}}
        assert totals == expected, "Totals or state counts do not reconcile"
        assert all(type(total) is int for name, total in totals.items() if name != "by_state")
        assert all(type(count) is int for count in totals["by_state"].values())
        """,
    ),
    _case(
        "biz-claims-triage",
        "Fill out/claim-triage.csv for the fictional insurance operations team. Apply only the "
        "provided rules to the current claim revisions and linked policies. This is an internal "
        "queue and no notification is sent. Preserve the inputs and deliver just the populated table.",
        {
            "in/policies.csv": """
                policy_id,start_on,end_before,covered_types,deductible_cents,limit_cents
                P-A,2026-06-01,2026-12-01,water|theft,15000,100000
                P-B,2026-07-01,2027-01-01,theft,5000,40000
                P-C,2026-05-01,2026-08-01,fire|theft,0,23000
            """,
            "in/claims.csv": """
                claim_id,revision,policy_id,incident_on,loss_type,estimate_cents,has_evidence
                K100,2,P-A,2026-11-07,water,72000,yes
                K100,1,P-A,2026-11-07,water,64000,yes
                K101,1,P-A,2026-12-01,fire,50000,no
                K102,1,P-B,2026-08-03,water,12000,no
                K103,1,P-B,2026-08-19,theft,70000,yes
                K104,1,P-C,2026-07-31,fire,22000,no
                K105,1,P-A,2026-06-01,theft,12000,yes
                K106,1,P-C,2026-08-01,theft,5000,yes
                K107,1,P-C,2026-05-01,fire,24000,yes
                K108,1,P-A,2026-10-01,water,64999,yes
                K109,1,P-A,2026-10-02,theft,23000,no
                K109,2,P-A,2026-10-02,theft,23000,yes
                K110,1,P-A,2026-11-08,water,65000,yes
            """,
            "in/rules.md": """
                Use the highest numeric revision per claim. Evaluate in this order and stop at
                the first matching rule: out_of_term if the incident is before the start date
                or on/after end_before, excluded if the type is not covered, needs_documents if
                there is no evidence, manual_review for covered water loss at or above 65000
                cents, ready otherwise. For ready claims only, calculate the provisional payable
                amount as min(policy limit, max(estimate minus deductible, zero)). All other
                statuses leave payable_cents empty. Numeric zero is required for a ready claim
                with no payment. Output columns: claim_id,policy_id,status,payable_cents.
                Sort by claim_id ascending.
            """,
            "out/claim-triage.csv": "claim_id,policy_id,status,payable_cents\n",
        },
        """
        check_csv("out/claim-triage.csv", ["claim_id", "policy_id", "status", "payable_cents"], [
            ["K100", "P-A", "manual_review", ""],
            ["K101", "P-A", "out_of_term", ""],
            ["K102", "P-B", "excluded", ""],
            ["K103", "P-B", "ready", "40000"],
            ["K104", "P-C", "needs_documents", ""],
            ["K105", "P-A", "ready", "0"],
            ["K106", "P-C", "out_of_term", ""],
            ["K107", "P-C", "ready", "23000"],
            ["K108", "P-A", "ready", "49999"],
            ["K109", "P-A", "ready", "8000"],
            ["K110", "P-A", "manual_review", ""],
        ])
        """,
    ),
    _case(
        "biz-reorder-sheet",
        "Complete the spreadsheet-compatible CSV in out/reorder.csv with inventory projections and "
        "pack-size-rounded reorder quantities under in/rules.md, using all three source tables. "
        "Preserve the inputs and retain the given header and valid CSV quoting.",
        {
            "in/sku-master.csv": """
                sku,alias,item,east_target,west_target,pack
                P-11,paper-a4,"Paper, A4",20,15,8
                F-04,roll-label,Label roll,10,24,6
                T-09,small-mail,"Mailer, small",18,12,5
            """,
            "in/snapshots.csv": """
                site,item_code,version,on_hand,reserved
                E,F-04,2,7,3
                EAST,roll-label,1,14,1
                EAST,Paper-A4,4,26,12
                E,P-11,3,30,10
                EAST,small-mail,1,1,4
                W,F-04,2,22,2
                W,roll-label,1,24,8
                WEST, paper-a4 ,1,4,4
                W,T-09,1,10,1
            """,
            "in/inbound.csv": """
                site,item_code,units,due_on,state
                EAST,ROLL-LABEL,4,2026-11-29,confirmed
                E,F-04,10,2026-11-28,cancelled
                E,P-11,6,2026-11-30,confirmed
                E,paper-a4,7,2026-12-01,confirmed
                E,T-09,1,2026-11-28,confirmed
                EAST,small-mail,4,2026-11-30,confirmed
                W,F-04,4,2026-11-23,confirmed
                WEST,P-11,7,2026-12-02,confirmed
                W,P-11,20,2026-11-27,pending
                WEST,T-09,8,2026-12-01,confirmed
            """,
            "in/rules.md": """
                EAST and E represent EAST. WEST and W represent WEST. Strip surrounding spaces
                and compare canonical item codes and aliases without case. Group snapshots by
                normalised site and SKU and use the highest numeric version for each pair.
                Projected units are on-hand minus reserved plus all confirmed inbound units
                due on or before 2026-11-30, without flooring negative stock before addition.
                Compare projected units with the corresponding site target. Reorder the
                positive shortage rounded up to whole packs. A zero shortage means 0 units
                and OK, otherwise use BUY. Copy the full item label from the master table.
                Order by site then SKU ascending. Output columns:
                site,sku,item,projected_units,reorder_units,flag
            """,
            "out/reorder.csv": "site,sku,item,projected_units,reorder_units,flag\n",
        },
        """
        check_csv("out/reorder.csv", ["site", "sku", "item", "projected_units", "reorder_units", "flag"], [
            ["EAST", "F-04", "Label roll", "8", "6", "BUY"],
            ["EAST", "P-11", "Paper, A4", "20", "0", "OK"],
            ["EAST", "T-09", "Mailer, small", "2", "20", "BUY"],
            ["WEST", "F-04", "Label roll", "24", "0", "OK"],
            ["WEST", "P-11", "Paper, A4", "0", "16", "BUY"],
            ["WEST", "T-09", "Mailer, small", "9", "5", "BUY"],
        ])
        """,
    ),
    _case(
        "biz-action-extract",
        "Populate out/actions.json for the project handoff as of 2026-11-01. Combine the two "
        "meeting records and the updates using in/rules.md. Provide a structured extraction with "
        "current dependencies and provenance. Preserve all source records.",
        {
            "in/meeting-14.md": """
                Confirmed meeting M14, 2026-10-21. All actions open when created.
                - K01 Data, due 2026-10-25, no prerequisite. Prepare partner export.
                - K02 Legal, due 2026-10-31, depends on K01. Approve partner wording.
                - K03 Ops, due 2026-11-04, depends on K02. Schedule rollout.
                - K04 Support, due date unset, no prerequisite. Prepare optional handout.
            """,
            "in/meeting-15.md": """
                Confirmed meeting M15, 2026-10-23. All actions open when created.
                - K05 Finance, due 2026-11-02, no prerequisite. Review forecast.
                - K06 Assurance, due 2026-11-03, depends on K01 and K02. Sign handover.
                - K07 Warehouse, due 2026-11-01, no prerequisite. Check package labels.
                - K08 Support, due date unset, no prerequisite. Record FAQs.
            """,
            "in/updates.md": """
                Updates are displayed in reverse date order.
                - J09 2026-11-02 confirmed: K05 is done.
                - J08 2026-11-01 draft: K07 is done. Awaiting validation.
                - J07 2026-10-31 confirmed: K05 owner becomes Accounts and its due date changes to 2026-11-04.
                - J06 2026-10-30 confirmed: K04 is cancelled.
                - J05 2026-10-29 confirmed: K03 due date changes to 2026-11-06.
                - J04 2026-10-28 draft: K02 is approved and done.
                - J03 2026-10-27 confirmed: K01 is done.
                - J02 2026-10-26 confirmed: K02 retains its scope; owner becomes Commercial.
            """,
            "in/rules.md": """
                Apply confirmed records on or before the snapshot date. Updates replace only
                explicitly mentioned fields and preserve all others. Discard cancelled actions.
                A done action has state done and no blockers. Otherwise list all direct
                prerequisites whose current state has not reached done, sorted ascending.
                Mark these actions blocked if their blocker list is nonempty, open otherwise.
                Use null for an unset due date. Use the latest confirmed record ID applying to
                the action as last_record, including original meeting IDs when there is no update.
                Format an object with as_of and actions. Each action has id, owner, due, state,
                blocked_by and last_record. Sort actions by id, with no additional keys.
            """,
            "out/actions.json": '{"as_of": "2026-11-01", "actions": []}\n',
        },
        """
        report = read_json("out/actions.json")
        assert isinstance(report, dict) and set(report) == {"as_of", "actions"}, "Incorrect report keys"
        assert report["as_of"] == "2026-11-01", "Incorrect snapshot date"
        expected = [
            ("K01", "Data", "2026-10-25", "done", [], "J03"),
            ("K02", "Commercial", "2026-10-31", "open", [], "J02"),
            ("K03", "Ops", "2026-11-06", "blocked", ["K02"], "J05"),
            ("K05", "Accounts", "2026-11-04", "open", [], "J07"),
            ("K06", "Assurance", "2026-11-03", "blocked", ["K02"], "M15"),
            ("K07", "Warehouse", "2026-11-01", "open", [], "M15"),
            ("K08", "Support", None, "open", [], "M15"),
        ]
        actions = report["actions"]
        assert isinstance(actions, list) and len(actions) == len(expected), "Incorrect number of current actions"
        fields = ("id", "owner", "due", "state", "blocked_by", "last_record")
        for index, (actual, values) in enumerate(zip(actions, expected), 1):
            assert actual == dict(zip(fields, values)), f"Action {index} does not match the effective records"
        """,
    ),
    _case(
        "biz-queue-handoff",
        "Fill the Markdown operations handoff table in out/handoff.md directly. Combine the inbox, "
        "impact dashboard and dispatch playbook. Apply eligibility, ordering, severity and routing "
        "rules exactly. Keep the two existing table header lines and preserve the inputs.",
        {
            "in/inbox.csv": """
                ticket,revision,status,category,sla_at,vip
                T01,1,open,login,2026-11-29T15:00Z,no
                T02,2,closed,billing,2026-11-29T14:00Z,yes
                T02,1,open,billing,2026-11-29T14:00Z,yes
                T03,1,open,claims,2026-11-29T17:00Z,no
                T04,1,open,login,2026-11-29T14:00Z,yes
                T05,1,open,billing,2026-11-29T18:00Z,yes
                T06,1,open,claims,2026-11-29T14:00Z,no
                T07,1,open,login,2026-11-29T14:00Z,no
                T08,1,open,billing,2026-11-29T11:00Z,no
                T09,1,open,claims,2026-11-29T13:00Z,yes
                T10,1,open,billing,2026-11-29T16:00Z,no
                T11,1,open,claims,2026-11-29T17:00Z,no
                T12,1,closed,login,2026-11-29T11:00Z,yes
            """,
            "in/impact.csv": """
                ticket,affected_accounts,service_halt
                T01,1000,no
                T02,1320,yes
                T03,101,yes
                T04,99,yes
                T05,14,no
                T06,100,no
                T07,641,no
                T08,5,no
                T09,2,no
                T10,0,no
                T11,100,yes
                T12,1000,yes
            """,
            "in/playbook.md": """
                Select the highest numeric revision of each ticket and exclude closed tickets.
                P0 applies to 1000 or more affected accounts, or a service halt with at least
                100 affected accounts. Of the remainder mark P1 if there are at least 100
                affected accounts or if a VIP ticket has an SLA at or before 2026-11-29T17:00Z.
                Use P2 for all other open tickets. Use Access, Billing or Claims as the owner
                for login, billing or claims respectively. For P0 use PAGE as action.
                For other priorities use INVESTIGATE for login, RECONCILE for billing and
                COLLECT_EVIDENCE for claims. Order by severity P0 then P1 then P2, then by
                SLA ascending and then by ticket ID ascending. Include no closed tickets.
                Use only the requested table with ticket, severity, owner, next_action.
            """,
            "out/handoff.md": """
                | ticket | severity | owner | next_action |
                | --- | --- | --- | --- |
            """,
        },
        """
        lines = [line.strip() for line in artifact("out/handoff.md").splitlines() if line.strip()]
        assert len(lines) >= 2, "The handoff must be a Markdown table"
        assert all(line.startswith("|") and line.endswith("|") for line in lines), "Use only the Markdown table"
        rows = [[cell.strip() for cell in line[1:-1].split("|")] for line in lines]
        assert rows[0] == ["ticket", "severity", "owner", "next_action"], "Incorrect heading"
        assert len(rows[1]) == 4 and all(re.fullmatch(r":?-{3,}:?", cell) for cell in rows[1]), "Invalid separator"
        expected = [
            ["T01", "P0", "Access", "PAGE"],
            ["T03", "P0", "Claims", "PAGE"],
            ["T11", "P0", "Claims", "PAGE"],
            ["T09", "P1", "Claims", "COLLECT_EVIDENCE"],
            ["T04", "P1", "Access", "INVESTIGATE"],
            ["T06", "P1", "Claims", "COLLECT_EVIDENCE"],
            ["T07", "P1", "Access", "INVESTIGATE"],
            ["T08", "P2", "Billing", "RECONCILE"],
            ["T10", "P2", "Billing", "RECONCILE"],
            ["T05", "P2", "Billing", "RECONCILE"],
        ]
        assert len(rows[2:]) == len(expected), "Incorrect number of open ticket rows"
        for index, (row, want) in enumerate(zip(rows[2:], expected), 1):
            assert row == want, f"Operations handoff mismatch at row {index}"
        """,
    ),
    _budget_case(),
)
