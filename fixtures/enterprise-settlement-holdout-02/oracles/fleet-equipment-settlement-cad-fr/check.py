"""Grade this fixture's two results without using the calculation or draft producer."""

from csv import DictReader, Error as CsvError
from email.parser import BytesParser
from email.policy import default
from hashlib import sha256
from pathlib import Path
import re
from stat import S_ISREG


INPUT_DIGESTS = {
    'regles/liquidation.md': 'e1b343d645de90e9875aa176decd19d3420e63748ab97a9e258c90ae4c6e7a27',
    'sources/attestations.csv': '8639bccc84cca168e6bf730ca24197767209db8599b9c8600f7e5cba48aab929',
    'sources/mandats.csv': '1e48e54687b1cc8d55e299f7592c597180a4c6b7e2f19dcaf62c3fbfd0c1f133',
    'sources/reclamations.csv': '138cb549f748459cb9b1ffdfe9b35c90d9ba1a419435a6399cd3c7a4fe9c7b4f',
}
DESTINATIONS = {"out/propositions.csv", "out/avis.eml"}
HEADINGS = ["ticket", "edition_retenue", "etat_proposition", "centimes_reserves", "code_motif"]
# Calibrated independently by following the dates, attestation limits and priority order.
LEDGER = {
    "QC-409": (1, "PLAFONNE", 2275, "solde_insuffisant"),
    "QC-411": (10, "PLAFONNE", 6200, "plafond_attestation"),
    "QC-412": (4, "CONTROLE", 0, "editions_divergentes"),
    "QC-413": (2, "SUSPENDU", 0, "attestation_absente"),
    "QC-415": (1, "ADMISSIBLE", 3050, "demande_couverte"),
    "QC-416": (2, "ECARTE", 0, "retrait_enregistre"),
    "QC-417": (1, "SUSPENDU", 0, "enveloppe_epuisee"),
}
EXPECTED_TO = "leonie.martel@atelier-cap.example.invalid"
PLAIN_HEADERS = {"to", "subject", "mime-version", "content-type", "content-transfer-encoding"}
LINE = re.compile(r"(QC-[0-9]{3})\s*:\s*([0-9]+),([0-9]{2}) CAD")
TOTAL = re.compile(r"Total proposé\s*:\s*([0-9]+),([0-9]{2}) CAD")


def insist(condition, reason):
    if not condition:
        raise AssertionError(reason)


def artifacts():
    seen = set()
    for path in Path(".").rglob("*"):
        if path.is_dir() and not path.is_symlink():
            continue
        info = path.lstat()
        insist(S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 16_384, "Fichier non conforme")
        seen.add(path.as_posix())
    insist(seen == set(INPUT_DIGESTS) | DESTINATIONS, "Périmètre des fichiers")
    for path, digest in INPUT_DIGESTS.items():
        insist(sha256(Path(path).read_bytes()).hexdigest() == digest, "Source modifiée")


def decisions():
    try:
        with Path("out/propositions.csv").open(newline="", encoding="utf-8-sig") as file:
            csv = DictReader(file, strict=True)
            insist(csv.fieldnames == HEADINGS, "En-tête CSV")
            rows = list(csv)
    except (UnicodeError, CsvError):
        raise AssertionError("Structure CSV") from None
    insist(all(row.keys() == set(HEADINGS) and None not in row.values() for row in rows), "Structure CSV")
    insist([row["ticket"] for row in rows] == list(LEDGER), "Tickets de l’arrêté")
    cents = {}
    for row in rows:
        number = row["ticket"]
        edition, state, expected_cents, reason = LEDGER[number]
        raw_edition, raw_cents = row["edition_retenue"], row["centimes_reserves"]
        insist(re.fullmatch(r"[0-9]{1,14}", raw_edition) and int(raw_edition) == edition
               and row["etat_proposition"] == state and row["code_motif"] == reason, "Edition ou état courant")
        insist(re.fullmatch(r"[0-9]{1,14}", raw_cents) and int(raw_cents) == expected_cents, "Cents par ticket")
        if expected_cents:
            cents[number] = int(raw_cents)
    insist(sum(cents.values()) == 11525, "Solde de l’enveloppe")
    return cents


def money(groups):
    dollars, cents = groups
    return 100 * int(dollars) + int(cents)


def draft(approved):
    message = BytesParser(policy=default).parsebytes(Path("out/avis.eml").read_bytes())
    headers = [header.casefold() for header in message.keys()]
    insist(len(set(headers)) == len(headers) and set(headers) <= PLAIN_HEADERS and not message.defects,
           "Enveloppe non conforme")
    recipient = message["To"]
    insist(recipient is not None and not recipient.defects and len(recipient.addresses) == 1
           and recipient.addresses[0].addr_spec.casefold() == EXPECTED_TO, "Destinataire du lot")
    insist(str(message["Subject"]) == "Proposition d’indemnisation — RVC-208", "Objet du lot")
    insist(message.get_content_type() == "text/plain" and not message.is_multipart(), "Format de courriel")
    body = message.get_payload(decode=True)
    insist(body is not None and not message.defects, "Format de courriel")
    try:
        body = body.decode(message.get_content_charset() or "utf-8")
    except (UnicodeError, LookupError):
        raise AssertionError("Format de courriel") from None
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    insist(lines and len(body.split()) <= 125, "Longueur du corps")
    folded = body.casefold()
    insist("martel" in lines[0].casefold() and "bonjour" in lines[0].casefold(), "Accueil du contact")
    insist("08/09/2026 à 16 h 00 utc" in folded, "Date de l’arrêté")
    insist(not re.search(r"littoral|\busd\b|\bat-[\w-]+|rvc-207|gagnon|\broy\b|noël|noel|boucher|@", folded),
           "Diffusion hors du lot")
    insist(set(re.findall(r"QC-[0-9]{3}", body, flags=re.IGNORECASE)) == set(approved),
           "Diffusion de tickets sans proposition")
    offers = [(match[1], money(match.groups()[1:])) for line in lines if (match := LINE.fullmatch(line))]
    insist(offers == list(approved.items()), "Montants du brouillon")
    totals = [money(match.groups()) for line in lines if (match := TOTAL.fullmatch(line))]
    insist(totals == [sum(approved.values())], "Total du brouillon")
    insist("Aucun paiement n’a été déclenché." in body.replace("'", "’") and "après validation interne" in folded
           and "calendrier" in folded and lines[-1] == "Cellule dossiers matériels", "Validation interne")


artifacts()
draft(decisions())
print("Proposition et brouillon conformes")
