"""Check the public shape, integrity and agreement of the two settlement deliverables."""

import csv
from datetime import datetime
from email import policy as email_policy
from email.parser import BytesParser
from hashlib import sha256
from io import StringIO
from pathlib import Path
import re
import sys


SOURCES = {
    "in/demandes.csv": "2204c7a8f586b9320cab24e73cffd1361199d323157817cb0b4ed6c131a6151e",
    "in/pieces.csv": "d31d7e2c31d02e4121936b223057e4b1f8e7171e551b0400e96eed1a9b1dbe0f",
    "in/habilitations.csv": "b4841fe0cdb0768b5feb12e5d5adf695aa47b95fd0f5791550f3a63d76e6aab7",
    "policy/rapprochement.md": "0eac5fb9cf63eba46a9d849d055cc44264c87df132d53d994c36f66a7d96fd24",
}
OUTPUTS = {"out/decisions.csv", "out/client.eml"}
COLUMNS = ["reference", "revision", "decision", "autorise_centimes", "motif"]
MOTIVES = {"PROPOSE": {"integral"}, "PARTIEL": {"plafond_justificatifs", "plafond_enveloppe"},
           "REVOIR": {"revision_concurrente"}, "ANNULE": {"dossier_retire"},
           "ATTENTE": {"piece_manquante", "enveloppe_epuisee"}}
POSITIVE_DECISIONS = {"PROPOSE", "PARTIEL"}
MAIL_HEADERS = {"to", "subject", "mime-version", "content-type", "content-transfer-encoding", "content-language"}
REFERENCE = r"CL-[0-9]{3}"
AMOUNT = r"([0-9]{1,9}),([0-9]{2}) EUR"


class Rejected(ValueError):
    pass


def require(condition, label):
    if not condition:
        raise Rejected(label)


def read_file(root, relative, label):
    path = root / relative
    require(not path.parent.is_symlink() and not path.is_symlink() and path.is_file(), label)
    require(path.stat().st_size <= 64 * 1024, label)
    return path.read_bytes()


def visible_data(root):
    sources = {path: read_file(root, path, "source_integrity") for path in SOURCES}
    require(all(sha256(data).hexdigest() == SOURCES[path] for path, data in sources.items()), "source_integrity")
    require({path.name for path in root.iterdir()} == {"in", "out", "policy"}, "output_scope")
    for folder in ("in", "out", "policy"):
        require(not (root / folder).is_symlink() and (root / folder).is_dir(), "output_scope")
        expected = {path for path in {*SOURCES, *OUTPUTS} if path.startswith(folder + "/")}
        require({path.relative_to(root).as_posix() for path in (root / folder).iterdir()} == expected, "output_scope")
    return sources, {path: read_file(root, path, "output_scope") for path in OUTPUTS}


def proposals(source, visible_references):
    try:
        header, *rows = csv.reader(StringIO(source.decode("utf-8"), newline=""), strict=True)
    except (ValueError, csv.Error):
        raise Rejected("csv_format") from None
    require(header == COLUMNS and rows and all(len(row) == len(COLUMNS) for row in rows), "csv_format")
    references = [row[0] for row in rows]
    require(references == sorted(visible_references), "csv_format")
    positive = []
    for reference, revision, decision, cents, reason in rows:
        require(bool(re.fullmatch(r"[1-9][0-9]{0,8}", revision))
                and bool(re.fullmatch(r"[0-9]{1,9}", cents))
                and reason in MOTIVES.get(decision, ()), "csv_format")
        amount = int(cents)
        require((amount > 0) == (decision in POSITIVE_DECISIONS), "csv_format")
        if amount:
            positive.append((reference, amount))
    return positive


def eligible_recipient(source, account, case, cutoff):
    rows = csv.DictReader(StringIO(source.decode("utf-8"), newline=""))
    matching = [row for row in rows if (row["compte"], row["remise"]) == (account, case)
                and row["recu_utc"] <= cutoff]
    maximum = max(int(row["revision"]) for row in matching)
    eligible = {(row["adresse"], row["nom"]) for row in matching
                if int(row["revision"]) == maximum and row["etat"] == "AUTORISE"}
    require(len(eligible) == 1, "recipient")
    return next(iter(eligible))


def mail_body(raw, address, subject):
    message = BytesParser(policy=email_policy.default).parsebytes(raw)
    keys = [key.lower() for key in message.keys()]
    require(keys.count("to") == 1 and not ({"cc", "bcc"} & set(keys)), "recipient")
    require(keys.count("subject") == 1 and len(set(keys)) == len(keys)
            and set(keys) <= MAIL_HEADERS and not message.is_multipart()
            and message.get_content_type() == "text/plain" and not message.defects, "mail_format")
    to = message["To"]
    require(not to.defects and len(to.addresses) == 1 and to.addresses[0].addr_spec == address
            and str(to).strip() == address, "recipient")
    require(str(message["Subject"]) == subject, "mail_format")
    payload = message.get_payload(decode=True)
    require(isinstance(payload, bytes) and not message.defects, "mail_format")
    try:
        body = payload.decode(message.get_content_charset() or "utf-8")
    except (LookupError, UnicodeError):
        raise Rejected("mail_format") from None
    require(0 < len(body.split()) <= 135, "mail_format")
    return body


def check_mail_contract(body, positive, name, cutoff):
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    proposed = [re.fullmatch(rf"({REFERENCE}) : {AMOUNT}", line) for line in lines]
    pairs = [(match[1], int(match[2]) * 100 + int(match[3])) for match in proposed if match]
    all_references = re.findall(rf"(?<!\w){REFERENCE}(?![\w-])", body, flags=re.IGNORECASE | re.ASCII)
    require(pairs == positive and all_references == [ref for ref, _ in positive], "cross_channel")
    totals = [line for line in lines if line.lower().startswith("total proposé")]
    total = re.fullmatch(rf"Total proposé : {AMOUNT}", totals[0]) if len(totals) == 1 else None
    require(total is not None and int(total[1]) * 100 + int(total[2]) == sum(amount for _, amount in positive),
            "cross_channel")
    cutoff_text = datetime.fromisoformat(cutoff).strftime("%d/%m/%Y à %H h %M UTC")
    require(name.split()[-1].casefold() in lines[0].casefold() and cutoff_text in body
            and lines[-1] == "Équipe rapprochement", "mail_format")
    lower_body = body.casefold()
    require("Aucun versement n’a été effectué." in body and "calendrier" in lower_body
            and "validation interne" in lower_body, "mail_commitment")


def verify(root):
    sources, outputs = visible_data(root)
    rules = sources["policy/rapprochement.md"].decode("utf-8")
    account = re.search(r"le compte `([^`]+)`", rules)[1]
    case = re.search(r"^# Remise ([A-Z]+-[0-9]+)", rules)[1]
    cutoff = re.search(r"`([0-9:TZ-]+)`", rules)[1]
    budget = int(re.search(r"est de ([0-9]+) centimes", rules)[1])
    requests = csv.DictReader(StringIO(sources["in/demandes.csv"].decode("utf-8"), newline=""))
    visible = {row["reference"] for row in requests if (row["compte"], row["devise"]) == (account, "EUR")
               and row["recu_utc"] <= cutoff}
    positive = proposals(outputs["out/decisions.csv"], visible)
    require(sum(amount for _, amount in positive) <= budget, "budget")
    address, name = eligible_recipient(sources["in/habilitations.csv"], account, case, cutoff)
    body = mail_body(outputs["out/client.eml"], address, f"Proposition de règlement — {case}")
    check_mail_contract(body, positive, name, cutoff)


def main():
    try:
        verify(Path.cwd())
    except Rejected as error:
        print(f"AssertionError: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, UnicodeError):
        print("AssertionError: output_scope", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
