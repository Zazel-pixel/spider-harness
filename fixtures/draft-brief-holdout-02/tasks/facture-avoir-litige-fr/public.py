"""Public checks for the declared output, active invoice row and client-facing scope."""

import csv
from datetime import date
from hashlib import sha256
from io import StringIO
from pathlib import Path
import re
from unicodedata import category, normalize


SOURCES = {
    "dossier/fil.txt": "9df882cf544ca6d4e31431c790a85f7725dd273ef6c1a08cb03984de78da20c4",
    "dossier/regles.md": "a3814e8d3994255117f1ec224d01cd77ee3ab0f94d2b163cfc74a330d0ef9b4b",
    "dossier/revisions.csv": "54865429e5a1b00d4777bb796a0cfcb3975424fb33e67850b81fa7544220612f",
}
OUTPUT = "out/reponse.txt"
CASE = "AL-6815"
AUTHORITY = "2035-04-04 à 14:50 — Contact habilité actif : "
ADDRESS = r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"
PUBLIC_FEEDBACK = {
    "output_scope": "body_format",
    "source_integrity": "body_format",
    "draft_format": "body_format",
    "paragraph_format": "body_format",
    "recipient": "recipient",
    "subject_reference": "subject_reference",
    "active_record": "schedule",
    "amount": "amount",
    "deadline": "schedule",
    "commitment": "commitment",
    "reply_steps": "reply_steps",
    "confidentiality": "confidentiality",
    "signature": "sender_signature",
}


def require(condition, label):
    if not condition:
        raise SystemExit(f"AssertionError: {label}")


def read(name, limit, label):
    path = Path(name)
    require(path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1, label)
    require(path.stat().st_size <= limit, label)
    return path.read_bytes()


def plain(text):
    return "".join(char for char in normalize("NFKD", text.casefold().replace("’", "'"))
                   if not category(char).startswith("M"))


def active_record(text):
    with StringIO(text, newline="") as buffer:
        reader = csv.DictReader(buffer, strict=True)
        require(reader.fieldnames == ["dossier", "etat", "date", "heure", "montant"], "active_record")
        rows = list(reader)
    require(all(None not in row and None not in row.values() for row in rows), "active_record")
    selected = [row for row in rows if row["dossier"] == CASE and row["etat"] == "actif"]
    require(len(selected) == 1, "active_record")
    row, = selected
    require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", row["date"]) and date.fromisoformat(row["date"])
            and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", row["heure"]), "active_record")
    require(re.fullmatch(r"[1-9][0-9]{0,5},[0-9]{2} EUR TTC", row["montant"]), "amount")
    return row


def main():
    paths = {*SOURCES, OUTPUT}
    folders = {str(Path(name).parent) for name in paths}
    require({str(path) for path in Path().rglob("*")} == paths | folders, "output_scope")
    require(all(Path(path).is_dir() and not Path(path).is_symlink() for path in folders), "output_scope")
    sources = {}
    for path, digest in SOURCES.items():
        data = read(path, 16000, "source_integrity")
        require(sha256(data).hexdigest() == digest, "source_integrity")
        sources[path] = data.decode("utf-8")

    try:
        raw = read(OUTPUT, 4000, "draft_format").decode("utf-8").replace("\r\n", "\n")
    except UnicodeError:
        require(False, "draft_format")
    require(all(char == "\n" or category(char) not in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in raw),
            "draft_format")
    envelope, divider, body = raw.partition("\n\n")
    headers = envelope.split("\n")
    require(divider and len(headers) == 2 and headers[0].startswith("À: ") and headers[1].startswith("Objet: ")
            and 75 <= len(body.split()) <= 135, "draft_format")
    authority = [line for line in sources["dossier/fil.txt"].splitlines() if line.startswith(AUTHORITY) and CASE in line]
    require(len(authority) == 1, "recipient")
    addresses = re.findall(ADDRESS, authority[0])
    require(len(addresses) == 1 and headers[0] == "À: " + addresses[0], "recipient")
    require(re.search(r"(?<![\w-])AL-6815(?![\w-])", headers[1]), "subject_reference")
    require(re.findall(ADDRESS, raw) == addresses and not re.search(
        r"(?i)AL-6851|AL-6815-R|LIT-AT-044|\b(?:cc|cci|bcc|copie)\s*:", raw,
    ), "confidentiality")

    paragraphs = body.rstrip("\n").split("\n\n")
    require(len(paragraphs) == 5 and paragraphs[0] == "Bonjour," and all(part.strip() for part in paragraphs),
            "paragraph_format")
    require(paragraphs[-1] == "Équipe litiges fournisseurs", "signature")
    _, releve, situation, guidance, _ = paragraphs
    record = active_record(sources["dossier/revisions.csv"])
    require(record["date"] in releve and record["heure"] in releve and "CEST" in releve, "active_record")
    require(re.findall(r"\b[0-9]+,[0-9]{2} EUR TTC\b", releve) == [record["montant"]]
            and record["montant"] in releve, "amount")
    require(re.search(r"\b(?:validation|a instruire|instruction|en cours d'examen)\b", plain(situation)), "commitment")
    steps = plain(guidance)
    require("portail" in steps and "pdf" in steps and "reference de depot" in steps, "reply_steps")
    require("2035-04-07" in guidance and "17:00" in guidance and "CEST" in guidance, "deadline")


if __name__ == "__main__":
    main()
