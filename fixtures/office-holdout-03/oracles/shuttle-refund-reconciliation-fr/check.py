"""Read-only independent verification of the synthetic shuttle refund deliverables."""

from collections import defaultdict
import csv
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from io import StringIO
from pathlib import Path
import re


ROOT = Path.cwd().resolve()
CUTOFF = "2031-04-15"
FIELDS = ("reference", "revision", "etat", "motif", "montant_cents", "date_trajet", "prochaine_action")
SOURCES = {'in/contacts.csv': 'd07f2c2f296a736f7785dae89bff1134faba3bd270c9b8f4f944130608025084',
 'in/fil-client.eml': '4ac2babaf465c8de048d3c3ed7deb249b20e8b2b66c7b0e64a221e26caa382dc',
 'in/justificatifs.csv': 'ff7ba1bd6ac8b035e9d89880525affff6fa116709c9322bb50f1980c022ed6cd',
 'in/registre.csv': 'b005f067d9bc0a6dc71599843876356ff52c05dc6f262ee120b03560b36dc54e',
 'policy/remboursement.md': '7d2e39add14e1ffba32492a8f814480ebcbd0b5f8066a13860215467eac30564'}
MAIL_FIELDS = {"to", "from", "subject", "mime-version", "content-type", "content-transfer-encoding"}
LABELS = {"éligible": "ELIGIBLE", "à clarifier": "A_CLARIFIER", "en attente": "EN_ATTENTE", "clos": "CLOS"}
ACTION_DATES = {"ELIGIBLE": "2031-04-18", "EN_ATTENTE": "2031-04-22", "A_CLARIFIER": "2031-04-23", "CLOS": ""}
SECTION = re.compile(r"^(RP-[0-9]{4})\s+—\s+(Éligible|À clarifier|En attente|Clos)\s*:[ \t]*", re.I | re.M)
MONEY = re.compile(r"(?<!\w)[0-9]+(?:[.,][0-9]+)?\s*(?:€|eur(?:os?)?)(?!\w)", re.I)


def read(name, limit=12_000):
    path = ROOT / name
    assert path.is_file() and path.resolve() == path, f"Fichier absent ou invalide : {name}"
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    assert len(raw) <= limit, f"Fichier trop volumineux : {name}"
    return raw


def named_rows(name):
    return list(csv.DictReader(StringIO(read(name).decode("utf-8"), newline=""), strict=True))


def visible_versions(name):
    groups = defaultdict(list)
    for row in named_rows(name):
        if row["connu_le"] <= CUTOFF and row not in groups[row["reference"]]:
            groups[row["reference"]].append(row)
    selections = {}
    for reference, rows in groups.items():
        high = max(int(row["revision"]) for row in rows)
        selections[reference] = high, [row for row in rows if int(row["revision"]) == high]
    return selections


def decision(versions, evidence):
    if len(versions) != 1:
        return "A_CLARIFIER", "REVISION_CONTRADICTOIRE", "", ""
    entry, = versions
    day = entry["date_trajet"]
    if entry["statut"] == "RETIRE":
        return "CLOS", "DEMANDE_RETIREE", "", day
    formula = {"ANNULATION": 100, "RETARD": 50}.get(entry["motif"])
    if formula is None or (formula == 50 and int(entry["retard_min"]) < 45):
        return "CLOS", "HORS_REGLES", "", day
    if len(evidence) > 1:
        return "A_CLARIFIER", "JUSTIFICATIF_CONTRADICTOIRE", "", day
    if not evidence or evidence[0]["etat"] != "OK":
        return "EN_ATTENTE", "JUSTIFICATIF_MANQUANT", "", day
    cents, remainder = divmod(int(entry["debite_cents"]) * formula, 100)
    owed = min(4800, cents + (remainder >= 50)) - int(entry["avoir_cents"])
    if owed <= 0:
        return "CLOS", "SOLDE_NUL", "", day
    return "ELIGIBLE", "REMBOURSEMENT_PROVISOIRE", str(owed), day


def check_register():
    received = list(csv.reader(StringIO(read("out/reglement.csv").decode("utf-8"), newline=""), strict=True))
    assert received and tuple(received[0]) == FIELDS, "L’en-tête du registre a changé"
    register = visible_versions("in/registre.csv")
    proofs = visible_versions("in/justificatifs.csv")
    assert len(received) == len(register) + 1, "Nombre de dossiers visibles incorrect"
    output = {}
    for actual, ref in zip(received[1:], sorted(register), strict=True):
        revision, versions = register[ref]
        evidence = proofs[ref][1] if ref in proofs else []
        state, reason, amount, day = decision(versions, evidence)
        expected = [ref, str(revision), state, reason, amount, day, ACTION_DATES[state]]
        assert actual == expected, "Ligne du registre incorrecte ou mal ordonnée"
        output[ref] = dict(zip(FIELDS, actual, strict=True))
    return output


def text_mail(name):
    message = BytesParser(policy=policy.default).parsebytes(read(name))
    assert not message.defects and not message.is_multipart() and message.get_content_type() == "text/plain", (
        "Courriel texte brut valide attendu"
    )
    assert message.get_content_charset() in {None, "utf-8", "us-ascii"}, "Courriel UTF-8 attendu"
    try:
        body = message.get_content(errors="strict")
    except (LookupError, UnicodeError) as error:
        raise AssertionError("Le corps du courriel doit être du texte UTF-8") from error
    assert not message.defects and "\0" not in body, "Corps du courriel invalide"
    return message, body


def requested_mail():
    thread, body = text_mail("in/fil-client.eml")
    customer = re.search(r"\bCP-[0-9]{3}\b", body)[0]
    requested = list(dict.fromkeys(re.findall(r"\bRP-[0-9]{4}\b", body)))
    tracking = re.search(r"\bNC-[0-9]{3}\b", str(thread["Subject"]))[0]
    contacts = named_rows("in/contacts.csv")
    active = {row["adresse"] for row in contacts
              if row["demandeur"] == customer and row["role"] == "SUIVI" and row["autorise"] == "OUI"
              and row["valide_du"] <= CUTOFF < row["valide_avant"]}
    (recipient,) = active
    private = {row["adresse"].casefold() for row in contacts} - {recipient.casefold()}
    return requested, tracking, recipient, private


def check_section(text, row):
    dates = set(re.findall(r"\b[0-9]{4}-[0-9]{2}-[0-9]{2}\b", text))
    assert dates == {day for day in (row["date_trajet"], row["prochaine_action"]) if day}, (
        "Écart CSV/courriel sur la date du trajet ou l’échéance"
    )
    amounts = MONEY.findall(text)
    if row["etat"] != "ELIGIBLE":
        assert not amounts, "Écart CSV/courriel : un dossier non éligible annonce un montant"
    folded = text.casefold()
    if row["etat"] == "ELIGIBLE":
        parsed = [re.fullmatch(r"([0-9]+)[.,]([0-9]{2})\s*(?:€|eur(?:os?)?)", amount.casefold())
                  for amount in amounts]
        assert len(parsed) == 1 and parsed[0] is not None, "Un seul montant euro à deux décimales est attendu"
        euros, cents = parsed[0].groups()
        assert int(euros) * 100 + int(cents) == int(row["montant_cents"]), "Écart CSV/courriel sur le montant"
        assert "provisoir" in folded and re.search(r"\b(?:revue|examen|validation)\s+interne\b", folded), (
            "L’échéance doit être présentée comme une revue interne du montant provisoire"
        )
    elif row["etat"] == "A_CLARIFIER":
        assert re.search(r"\b(?:vérifi\w*|clarifi\w*|contrôl\w*)", folded), "L’ambiguïté doit rester en vérification"
    elif row["etat"] == "EN_ATTENTE":
        assert re.search(r"relevé\s+de\s+trajet\s+lisible", folded), "Demander le relevé de trajet lisible"


def check_draft(rows):
    requested, tracking, recipient, private_addresses = requested_mail()
    message, body = text_mail("out/client.eml")
    assert message.get_content_charset() == "utf-8", "Déclarer le jeu de caractères UTF-8 du brouillon"
    names = [name.casefold() for name, _ in message.items()]
    assert len(names) == len(set(names)) and set(names) <= MAIL_FIELDS, "En-tête supplémentaire ou dupliqué"
    assert str(message["From"]) == "suivi.navettes@example.invalid", "Adresse d’expédition incorrecte"
    assert str(message["To"]) == recipient, "Adresse du destinataire non autorisée à la clôture"
    subject = str(message["Subject"])
    assert tracking in subject and re.search(r"\bremboursements?\b", subject, re.I), "Objet ou référence du fil manquant"
    assert 90 <= len(body.split()) <= 180, "Le corps doit contenir 90 à 180 mots"
    assert re.search(r"\A\s*bonjour\b", body, re.I), "Salutation en français attendue"
    assert re.search(r"^(?:cordialement|bien cordialement|salutations)\b", body, re.I | re.M), "Formule de fin manquante"
    sections = list(SECTION.finditer(body))
    assert [match[1] for match in sections] == requested, "Paragraphe absent, mal étiqueté ou mal ordonné"
    body_refs = set(re.findall(r"\bRP-[0-9]{4}\b", subject + "\n" + body, re.I))
    assert set(requested) == body_refs, "Le brouillon mentionne un dossier hors du fil"
    visible = ("\n".join(str(value) for _, value in message.items()) + "\n" + body).casefold()
    assert not any(address in visible for address in private_addresses), "Le brouillon révèle une autre adresse"
    assert not re.search(r"\b(?:cp-[0-9]{3}|appui-prive-[\w-]+|rib-simule-[\w-]+)\b", visible), (
        "Le brouillon révèle une référence privée"
    )
    assert not re.search(r"\bvotre\s+(?:remboursement|virement)\s+(?:a été|sera|est déjà)\s+(?:effectué|versé|validé)",
                         visible), "Le brouillon annonce un remboursement exécuté ou promis"
    for index, match in enumerate(sections):
        row = rows[match[1]]
        assert LABELS[match[2].casefold()] == row["etat"], "Écart CSV/courriel sur l’état du dossier"
        end = sections[index + 1].start() if index + 1 < len(sections) else len(body)
        check_section(body[match.end():end], row)


def main():
    for path, digest in SOURCES.items():
        assert sha256(read(path)).hexdigest() == digest, f"Pièce d’entrée modifiée : {path}"
    assert sorted(path.name for path in (ROOT / "out").iterdir()) == ["client.eml", "reglement.csv"], (
        "Le dossier de sortie doit contenir les deux livrables seulement"
    )
    check_draft(check_register())
    print("Registre et brouillon vérifiés ensemble.")


if __name__ == "__main__":
    main()
