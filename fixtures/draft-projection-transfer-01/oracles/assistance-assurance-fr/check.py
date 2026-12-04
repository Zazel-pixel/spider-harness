"""Independent factual score for the assistance proposal and validation steps."""

from hashlib import sha256
from pathlib import Path
import re
from unicodedata import category, normalize


EXPECTED_SOURCES = {
    "data/fil.txt": "c3bb726b76fb39c99fd0cc55458fe428096cdc6e001407348bb689f33e17b5ee",
    "data/options.csv": "e574cc30d42427acd87708f4217db73933bbef1eecd9b6cbc5ffdbafa613bb5e",
    "policy/assistance.md": "a6702f2374aa214e29221d634d8c4234552ed7bad402ab2efd13900a45da5dc7",
}
OUTPUT = "out/reponse.txt"
EXPIRATION = "Sans réponse complète au plus tard le 2034-02-12 à 17:00 CET, l’option expire."
SIGNATURE = "Nora Tissot, équipe Assistance Atelier"


def must(condition, label):
    if not condition:
        raise AssertionError(label)


def plain(text):
    return "".join(char for char in normalize("NFKD", text.casefold().replace("’", "'"))
                   if not category(char).startswith("M"))


def main():
    expected = {*EXPECTED_SOURCES, OUTPUT}
    folders = {str(Path(path).parent) for path in expected}
    must({str(path) for path in Path().rglob("*")} == expected | folders, "scope")
    must(all(Path(path).is_dir() and not Path(path).is_symlink() for path in folders), "scope")
    for path in map(Path, expected):
        must(path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1, "scope")
    for name, digest in EXPECTED_SOURCES.items():
        must(sha256(Path(name).read_bytes()).hexdigest() == digest, "source_integrity")

    try:
        with Path(OUTPUT).open("rb") as handle:
            data = handle.read(4001)
        must(len(data) <= 4000, "draft_format")
        draft = data.decode("utf-8").replace("\r\n", "\n")
    except UnicodeError:
        raise AssertionError("draft_format") from None
    must(all(char == "\n" or category(char) not in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in draft),
         "draft_format")
    headers, separator, body = draft.partition("\n\n")
    lines = headers.split("\n")
    must(separator and len(lines) == 2 and 70 <= len(body.split()) <= 125, "draft_format")
    must(lines[0] == "À: suivi@atelier-brume.invalid", "recipient")
    must(lines[1].startswith("Objet: ") and re.search(r"(?<![\w-])AC-408(?![\w-])", lines[1]), "reference")
    normalized = plain(body)
    confidentiality = plain(draft)
    must(not any(marker in confidentiality for marker in (
        "ac-418", "ac-408-archive", "box-317", "regie-du-clos", "hangar du clos", "ancienne halle",
    )) and "@" not in body and not re.search(r"(?m)^\s*(?:cc|cci|bcc|copie)\s*:", normalized), "disclosure")

    parts = [part.strip() for part in re.split(r"\n\s*\n", normalized) if part.strip()]
    must(any(all(fact in part for fact in ("2034-02-14", "08:15", "09:00", " cet", "pose d'une bache provisoire",
                                           "atelier brume", "acces lateral", "186,40 eur", "ttc")) for part in parts),
         "current_option")
    must(not any(value in normalized for value in ("2034-02-13", "15:30", "16:30", "147,90", "2034-02-15",
                                                   "254,10", "310,20")), "current_option")
    must(re.findall(r"\b[0-9]+,[0-9]{2}\s+eur\b", normalized) == ["186,40 eur"], "amount")
    must(re.search(r"\b(?:provisoire|indicatif|estimation)\b", normalized)
         and re.search(r"\b(?:ni|sans|pas|aucun\w*)\b[^.\n]{0,55}\bprise en charge\b", normalized)
         and re.search(r"\b(?:ni|sans|pas|aucun\w*)\b[^.\n]{0,55}\b(?:envoi|prestataire|intervention)\b", normalized)
         and not re.search(r"(?<!n')(?<!ne )\b(?:est|reste)\s+(?:deja\s+|bien\s+)?(?:acquis|garanti|confirme)(?:e)?\b",
                           normalized),
         "commitment")

    must(any(re.search(r"\bbon d'acces signe\b", part)
             and re.search(r"\b(?:joindre|joignez|transmett\w*|envoy\w*)\b", part) for part in parts),
         "signed_document")
    must(any(re.search(r"\b(?:repond\w*|reponse|retour)\b[^.\n]{0,40}\b(?:courriel|message)\b", part)
             and re.search(r"\b(?:ouvrir|ouverture|acces)\b", part)
             and re.search(r"\b(?:confirmer|confirmez|preciser|precisez|indiquer|indiquez)\b", part) for part in parts),
         "reply_and_access")
    must(any(re.search(r"\b(?:apres|une fois)\b[^.\n]{0,45}\b(?:verif\w*|controle\w*)\b", part)
             and re.search(r"\b(?:assistance)\b[^.\n]{0,65}\bpar ecrit\b", part) for part in parts)
         and re.search(r"\b(?:avant|aucun|aucune|ni|pas de)\b[^.\n]{0,65}\b(?:prestataire|envoi)\b", normalized),
         "written_confirmation")
    must(body.count(EXPIRATION) == 1, "expiration")
    must(body.rstrip().split("\n")[-1] == SIGNATURE, "signature")


if __name__ == "__main__":
    main()
