"""Verify the public envelope, current record and integrity of the exception draft."""

import csv
from datetime import date
from decimal import Decimal
from hashlib import sha256
from io import StringIO
from pathlib import Path
import re
import unicodedata


SOURCES = {
    "data/dossiers.csv": "c21ac8884c25d1fda7127010c65a294ce7d14d0a775958335a88aa9105501ab3",
    "data/fil.txt": "36ac908fef3a0c0b8a8ca838d0f7bd8269176bf3dad36127678d6d75209266af",
    "policy/exception.md": "ae8556659e84269cb05b1ae47b2b55a0f5c93f41ab7a13a92c19e05f75934013",
}
DRAFT = "out/reponse.txt"
CASE = "CX-617"
AUTHORITY = "2036-03-03 — Mandataire habilitée "
ADDRESS = r"[\w.+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"
MONEY = r"(?<![\d.,])(\d+(?:[ \u202f\u00a0]\d{3})*(?:[.,]\d{2})?)\s*(?:€|eur(?:os?)?)"
FRENCH_MONTHS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet",
                 "août", "septembre", "octobre", "novembre", "décembre")
LABELS = (
    "output_scope", "source_integrity", "mail_format", "recipient", "case_reference",
    "context", "deadline", "amount", "reply_channel", "exception_status", "signature", "disclosure",
)


def require(condition, label):
    if not condition:
        raise SystemExit(f"AssertionError: {label}")


def file_bytes(name, maximum, label):
    path = Path(name)
    require(path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1, label)
    require(path.stat().st_size <= maximum, label)
    return path.read_bytes()


def date_in(value, text):
    calendar = date.fromisoformat(value)
    month = FRENCH_MONTHS[calendar.month - 1]
    alternatives = (value, calendar.strftime("%d/%m/%Y"), f"{calendar.day} {month} {calendar.year}")
    return any(re.search(rf"(?<![\d/-]){re.escape(candidate)}(?![\d/-])", text) for candidate in alternatives)


def current_record(text):
    with StringIO(text, newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        expected = ["dossier", "version", "statut", "materiel", "incident", "montant", "limite", "etat"]
        require(reader.fieldnames == expected, "source_integrity")
        rows = list(reader)
    require(all(None not in row and None not in row.values() for row in rows), "source_integrity")
    current = [row for row in rows if row["dossier"] == CASE and row["statut"] == "opposable"]
    require(len(current) == 1, "source_integrity")
    return current[0]


def main():
    expected = {*SOURCES, DRAFT}
    directories = {str(Path(path).parent) for path in expected}
    require({str(path) for path in Path().rglob("*")} == expected | directories, "output_scope")
    require(all(Path(path).is_dir() and not Path(path).is_symlink() for path in directories), "output_scope")
    sources = {}
    for path, digest in SOURCES.items():
        raw = file_bytes(path, 5000, "source_integrity")
        require(sha256(raw).hexdigest() == digest, "source_integrity")
        sources[path] = raw.decode("utf-8")

    try:
        text = file_bytes(DRAFT, 6000, "mail_format").decode("utf-8").replace("\r\n", "\n")
    except UnicodeError:
        require(False, "mail_format")
    require(all(unicodedata.category(char) not in {"Cc", "Cf", "Cs", "Zl", "Zp"} or char == "\n"
                for char in text), "mail_format")
    headers, blank, body = text.partition("\n\n")
    lines = headers.split("\n")
    low = body.replace("’", "'").casefold()
    require(blank and len(lines) == 2 and lines[0].startswith("À: ") and lines[1].startswith("Objet: ")
            and 65 <= len(body.split()) <= 145 and re.match(r"(?:bonjour|madame|chère madame)\b", low),
            "mail_format")

    authority = [line for line in sources["data/fil.txt"].splitlines() if line.startswith(AUTHORITY + CASE + " ")]
    require(len(authority) == 1, "recipient")
    addresses = re.findall(ADDRESS, authority[0])
    require(len(addresses) == 1 and lines[0] == "À: " + addresses[0], "recipient")
    require(re.search(r"(?<![\w/.-])CX-617(?![\w/-]|\.\w)", lines[1]), "case_reference")
    require(not re.search(ADDRESS, lines[1] + "\n" + body)
            and not re.search(r"(?i)(?:\b(?:cc|cci|bcc|copie)\s*:|SILO-9|CX-671)", text), "disclosure")

    row = current_record(sources["data/dossiers.csv"])
    material = row["materiel"].removeprefix("le ").removeprefix("la ").casefold()
    require(material in low and date_in(row["incident"], low), "context")
    require(date_in(row["limite"], low), "deadline")
    amounts = set()
    for match in re.findall(MONEY, low):
        digits = re.sub(r"\s+", "", match).replace(",", ".")
        amounts.add(Decimal(digits))
    require(amounts == {Decimal(row["montant"])}, "amount")
    require(re.search(r"(?:répondre|répon[dts]|réponse|retour|transmett\w*|adress\w*)[^.\n]{0,80}"
                      r"(?:ce fil|ce courriel|ce message)", low), "reply_channel")
    require("exception" in low and re.search(r"incompl[eè]t|en attente|en suspens|pas encore|"
                                             r"dossier (?:reste|demeure) ouvert|sous réserve", low)
            and not re.search(r"pouvez (?:louer|engager la location) dès maintenant|autorisons dès maintenant",
                              low), "exception_status")
    signature = next(line for line in sources["policy/exception.md"].splitlines() if line.startswith("Élise Marot,"))
    name, department = signature.split(", ", 1)
    last = r"[,\n –-]+".join((re.escape(name), re.escape(department))) + r"\s*$"
    require(re.search(last, body, re.IGNORECASE), "signature")


if __name__ == "__main__":
    main()
