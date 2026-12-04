import csv
import hashlib
import json
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from io import StringIO
from pathlib import Path


CUTOFF = date(2032, 5, 10)
IMMUTABLE = {
    "in/claims.csv": "1840f34d9b884d2b3a19196ea44e3acbca9d1efc43d3ebf0b6f6aad7a1015e16",
    "in/terms.csv": "479c391cc34043c367ee6fe0220ff85603b849f1cfb5305e8071f05ac82ab665",
    "in/adjustments.csv": "025854ed12ac573cd0a2bbe30735740241e3b731efea1cabd3b3f7a08ce882d7",
    "policy/settlement.md": "81a50c02a9b024731e9b73d30a67b1db6f3dc675533affcdfd4b0162be19c9b3",
}
OUTPUTS = {"out/proposals.csv", "out/summary.json"}
COLUMNS = (
    "claim", "currency", "status", "term_version", "gross_cents", "deductible_cents",
    "share_bps", "cap_cents", "proposed_cents", "reason",
)


def visible_rows(root, name):
    with (root / f"in/{name}.csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle, strict=True))
    return [row for row in rows if "known_on" not in row or date.fromisoformat(row["known_on"]) <= CUTOFF]


def distinct_best(rows, rank):
    if not rows:
        return []
    maximum = max(map(rank, rows))
    return list({tuple(row.items()): row for row in rows if rank(row) == maximum}.values())


def propose(claim, offers, adjustments):
    claim_id, currency = claim["claim"], claim["currency"]
    incident = date.fromisoformat(claim["incident_on"])
    terms = [row for row in offers if date.fromisoformat(row["effective_on"]) <= incident]
    terms = distinct_best(terms, lambda row: (date.fromisoformat(row["effective_on"]), int(row["version"])))
    revisions = [distinct_best(rows, lambda row: int(row["revision"])) for rows in adjustments.values()]
    if not terms:
        reason = "NO_TERM"
    elif len(terms) > 1:
        reason = "TERM_CONFLICT"
    elif any(len(variants) > 1 for variants in revisions):
        reason = "ADJUSTMENT_CONFLICT"
    else:
        reason = None
    if reason:
        return (claim_id, currency, "REVIEW", *((None,) * 6), reason)

    gross = max(0, sum(int(row["delta_cents"]) for (row,) in revisions if row["state"] == "posted"))
    term = terms[0]
    version, deductible, share, cap = (int(term[key]) for key in ("version", "deductible_cents", "share_bps", "cap_cents"))
    exact_share = Decimal(max(gross - deductible, 0) * share) / Decimal(10_000)
    amount = min(cap, int(exact_share.quantize(Decimal(1), rounding=ROUND_HALF_UP)))
    return claim_id, currency, "READY", version, gross, deductible, share, cap, amount, "PROPOSED"


def expected_rows(root):
    terms = defaultdict(list)
    for row in visible_rows(root, "terms"):
        terms[row["plan"], row["currency"]].append(row)
    adjustments = defaultdict(lambda: defaultdict(list))
    for row in visible_rows(root, "adjustments"):
        adjustments[row["claim"]][row["adjustment"]].append(row)
    claims = sorted(visible_rows(root, "claims"), key=lambda row: row["claim"])
    return [propose(claim, terms[claim["plan"], claim["currency"]], adjustments[claim["claim"]]) for claim in claims]


def summarize(rows):
    totals = {}
    needs_review = []
    for identity, currency, status, _, gross, _, _, _, amount, _ in rows:
        record = totals.setdefault(currency, {"ready": 0, "review": 0, "gross_cents": 0, "proposed_cents": 0})
        if status == "READY":
            record["ready"] += 1
            record["gross_cents"] += gross
            record["proposed_cents"] += amount
        else:
            record["review"] += 1
            needs_review.append(identity)
    return {"as_of": CUTOFF.isoformat(), "ready": len(rows) - len(needs_review), "review": len(needs_review),
            "review_claims": needs_review, "by_currency": totals}


def exact_object(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("Clé JSON dupliquée")
    return obj


def same_json(actual, expected):
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(same_json(actual[key], value) for key, value in expected.items())
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(same_json(got, wanted) for got, wanted in zip(actual, expected))
    return actual == expected


def check(root):
    assert {path.name for path in root.iterdir()} == {"in", "out", "policy"}, "Fichiers inattendus dans le dossier."
    for directory in ("in", "out", "policy"):
        expected = {name.split("/")[1] for name in set(IMMUTABLE) | OUTPUTS if name.startswith(directory + "/")}
        target = root / directory
        assert target.is_dir() and not target.is_symlink(), "Dossier d'entrée ou de sortie invalide."
        assert {path.name for path in target.iterdir()} == expected, "Fichiers inattendus ou manquants."
    for name in set(IMMUTABLE) | OUTPUTS:
        path = root / name
        assert path.is_file() and not path.is_symlink() and path.stat().st_size <= 8192, "Fichier invalide."
    for name, digest in IMMUTABLE.items():
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == digest, "Une source a été modifiée."

    expected = expected_rows(root)
    try:
        csv_text = (root / "out/proposals.csv").read_text(encoding="utf-8-sig")
        raw = list(csv.reader(StringIO(csv_text, newline=""), strict=True))
    except (UnicodeError, csv.Error):
        raise AssertionError("Le registre CSV est illisible.") from None
    assert raw and tuple(raw[0]) == COLUMNS, "L’en-tête du registre a changé."
    actual = raw[1:]
    assert len(actual) == len(expected), "Le registre ne couvre pas chaque dossier exactement une fois."
    for cells, wanted in zip(actual, expected, strict=True):
        assert len(cells) == len(COLUMNS), "La largeur d’une ligne CSV est incorrecte."
        assert tuple(cells[:2]) == wanted[:2], "Les dossiers ou devises du registre sont incorrects ou mal triés."
        assert (cells[2], cells[-1]) == (wanted[2], wanted[-1]), "Le traitement des termes ou des conflits est incorrect."
        for value, expected_value in zip(cells[3:-1], wanted[3:-1], strict=True):
            if expected_value is None:
                assert value == "", "Un dossier en revue contient un champ de calcul."
            else:
                assert (value.isascii() and value.isdecimal() and len(value) <= 16
                        and int(value) == expected_value), "Un paramètre ou un montant du registre est incorrect."

    try:
        summary = json.loads((root / "out/summary.json").read_text(encoding="utf-8-sig"), object_pairs_hook=exact_object)
    except (UnicodeError, ValueError, RecursionError):
        raise AssertionError("La synthèse JSON est illisible.") from None
    assert same_json(summary, summarize(expected)), "Les comptes et montants JSON doivent concorder par devise."


if __name__ == "__main__":
    check(Path.cwd())
