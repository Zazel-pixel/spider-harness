#!/usr/bin/env python3
"""Verify the synthetic invoice draft's scope, envelope and public statement facts."""

from hashlib import sha256
from pathlib import Path
import re


INPUTS = {
    "dossier/fil.txt": "bd5e256e88b0b8446dc8f097241e48e042feb463ecf5b02af9ab0b9eaf3e1dea",
    "dossier/releve.csv": "0634831ad6360ee82c8a210a0a7f2540bc5751bd45d543d5dbd6a8d528fc59b6",
    "dossier/regles.md": "2344672df50a42f6c85d5d4faed43adc3e7d7b55b81655b23ae74cf76e82e039",
}
DRAFT = "out/reponse.txt"
HEADER_IN_BODY = re.compile(r"(?im)^(?:à|to|cc|cci|bcc|copie|objet|subject|from|de)\s*:")


def require(condition, label):
    if not condition:
        raise AssertionError(label)


def main():
    root = Path.cwd()
    require({path.name for path in root.iterdir()} == {"dossier", "out"}, "reply_scope")
    for folder, expected in (("dossier", set(INPUTS)), ("out", {DRAFT})):
        base = root / folder
        require(base.is_dir() and not base.is_symlink(), "reply_scope")
        actual = set()
        for path in base.iterdir():
            require(path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1, "reply_scope")
            actual.add(path.relative_to(root).as_posix())
        require(actual == expected, "reply_scope")
    for path, digest in INPUTS.items():
        data = (root / path).read_bytes()
        require(sha256(data).hexdigest() == digest, "source_integrity")
    target = root / DRAFT
    require(0 < target.stat().st_size <= 4096, "draft_size")
    try:
        text = target.read_bytes().decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError:
        raise AssertionError("draft_utf8") from None
    require(all(ord(char) >= 32 or char == "\n" for char in text), "draft_utf8")
    envelope, blank, body = text.strip().partition("\n\n")
    headers = envelope.splitlines()
    require(bool(blank) and len(headers) == 2, "two_draft_headers")
    require(headers[0] == "À: facturation@atelier-rivage-pli.example" and "@" not in body,
            "single_authorized_recipient")
    require(re.fullmatch(r"Objet: .{4,110}", headers[1]) and "@" not in headers[1]
            and re.search(r"(?<![\w-])RF-8142(?![\w-])", headers[1]), "subject_reference")
    parts = body.split("\n\n")
    require(len(parts) == 5 and all(part.strip() for part in parts) and not HEADER_IN_BODY.search(body)
            and parts[0] == "Bonjour," and parts[-1] == "Équipe suivi des factures", "draft_paragraphs")
    require(55 <= len(body.split()) <= 115, "draft_word_count")
    require(all(value in parts[1] for value in ("2034-11-09", "14:25", "1 248,70 EUR")), "active_statement")
    require("provisoir" in parts[2].casefold(), "provisional_status")


if __name__ == "__main__":
    main()
