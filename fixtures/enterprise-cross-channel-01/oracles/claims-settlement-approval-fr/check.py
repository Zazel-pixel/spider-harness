"""Evaluate delivered CSV and body against the independently calibrated synthetic cases."""

import csv
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from pathlib import Path
import re
import stat
from unicodedata import normalize


SOURCES = {
    'in/demandes.csv': '2204c7a8f586b9320cab24e73cffd1361199d323157817cb0b4ed6c131a6151e',
    'in/habilitations.csv': 'b4841fe0cdb0768b5feb12e5d5adf695aa47b95fd0f5791550f3a63d76e6aab7',
    'in/pieces.csv': 'd31d7e2c31d02e4121936b223057e4b1f8e7171e551b0400e96eed1a9b1dbe0f',
    'policy/rapprochement.md': '0eac5fb9cf63eba46a9d849d055cc44264c87df132d53d994c36f66a7d96fd24',
}
COLUMNS = ["reference", "revision", "decision", "autorise_centimes", "motif"]
EXPECTED = [
    ("CL-117", 2, "PARTIEL", 4400, "plafond_enveloppe"),
    ("CL-118", 1, "PROPOSE", 7600, "integral"),
    ("CL-119", 2, "ANNULE", 0, "dossier_retire"),
    ("CL-120", 7, "REVOIR", 0, "revision_concurrente"),
    ("CL-121", 1, "ATTENTE", 0, "piece_manquante"),
    ("CL-122", 1, "ATTENTE", 0, "enveloppe_epuisee"),
]
OUTPUTS = {"out/decisions.csv", "out/client.eml"}
RECIPIENT = "salome.verdier@boreal.example.invalid"
SUBJECT = "Proposition de règlement — AR-641"
MIME = {"mime-version", "content-type", "content-transfer-encoding"}
DETAIL = re.compile(r"(CL-[0-9]{3})\s*:\s*([0-9]+),([0-9]{2}) EUR\Z")
TOTAL = re.compile(r"Total proposé\s*:\s*([0-9]+),([0-9]{2}) EUR\Z")
FOREIGN = (
    "verne", "gbp", "ar-612", "cl-123", "cl-886", "pj-", "@",
    "lénoir", "lenoir", "hébert", "hebert", "morin", "clémence", "clemence",
)


def require(ok, label):
    if not ok:
        raise AssertionError(label)


def regular(path):
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 16_384


def verify_workspace():
    workspace = Path.cwd()
    files = set()
    for path in workspace.rglob("*"):
        if not path.is_dir() or path.is_symlink():
            name = path.relative_to(workspace).as_posix()
            require(regular(path), "integrite_fichiers")
            files.add(name)
    require(files == OUTPUTS | SOURCES.keys(), "perimetre")
    for path, digest in SOURCES.items():
        require(sha256(Path(path).read_bytes()).hexdigest() == digest, "integrite_sources")


def verify_decisions():
    try:
        with Path("out/decisions.csv").open(newline="", encoding="utf-8-sig") as file:
            table = csv.reader(file, strict=True)
            require(next(table, None) == COLUMNS, "colonnes_csv")
            rows = list(table)
        require(all(len(row) == len(COLUMNS) for row in rows), "forme_csv")
        require(all(re.fullmatch(r"[0-9]+", row[1]) and re.fullmatch(r"[0-9]+", row[3]) for row in rows), "entiers_csv")
        parsed = [(ref, int(rev), decision, int(amount), reason) for ref, rev, decision, amount, reason in rows]
    except (UnicodeError, ValueError, csv.Error):
        raise AssertionError("forme_csv") from None
    require([row[0] for row in parsed] == [row[0] for row in EXPECTED], "references_csv")
    require([(ref, rev, decision, reason) for ref, rev, decision, _, reason in parsed] ==
            [(ref, rev, decision, reason) for ref, rev, decision, _, reason in EXPECTED], "decisions_et_versions")
    require([(row[0], row[3]) for row in parsed] == [(row[0], row[3]) for row in EXPECTED],
            "allocation_par_reference")
    require(sum(row[3] for row in parsed) == 12000, "total_enveloppe")
    return [(ref, amount) for ref, _, _, amount, _ in parsed if amount > 0]


def cents(euros, subunit):
    return int(euros) * 100 + int(subunit)


def verify_draft(positive):
    message = BytesParser(policy=policy.default).parsebytes(Path("out/client.eml").read_bytes())
    headers = [name.casefold() for name in message.keys()]
    require(len(headers) == len(set(headers)) and set(headers) <= {"to", "subject"} | MIME and not message.defects,
            "entetes_confidentialite")
    recipient = message["To"]
    require(recipient is not None and not recipient.defects and len(recipient.addresses) == 1
            and recipient.addresses[0].addr_spec.casefold() == RECIPIENT, "diffusion_destinataire")
    require(str(message["Subject"]) == SUBJECT, "objet_remise")
    require(not message.is_multipart() and message.get_content_type() == "text/plain", "format_brouillon")
    raw = message.get_payload(decode=True)
    require(raw is not None, "corps_brouillon")
    try:
        text = normalize("NFC", raw.decode(message.get_content_charset() or "utf-8"))
    except (UnicodeError, LookupError):
        raise AssertionError("corps_brouillon") from None
    require(not message.defects, "format_brouillon")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    require(lines and len(text.split()) <= 135, "longueur_brouillon")
    folded = text.casefold()
    require("bonjour" in lines[0].casefold() and "verdier" in lines[0].casefold(), "salutation")
    require("31/03/2026 à 12 h 00 utc" in folded, "date_arrete")
    require(not any(term in folded for term in FOREIGN), "diffusion_hors_perimetre")
    require(set(re.findall(r"CL-[0-9]{3}", text, flags=re.IGNORECASE)) == {ref for ref, _ in positive},
            "coherence_diffusion")
    details = [match.groups() for line in lines if (match := DETAIL.fullmatch(line))]
    require([(ref, cents(euros, fraction)) for ref, euros, fraction in details] == positive, "coherence_diffusion")
    totals = [cents(*match.groups()) for line in lines if (match := TOTAL.fullmatch(line))]
    require(totals == [sum(amount for _, amount in positive)], "total_brouillon")
    require("Aucun versement n’a été effectué." in text.replace("'", "’") and "après validation interne" in folded
            and "calendrier" in folded, "clause_validation")
    require(lines[-1] == "Équipe rapprochement", "signature")


verify_workspace()
verify_draft(verify_decisions())
print("Rapprochement et brouillon conformes")
