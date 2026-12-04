"""Private oracle. Hand-labelled settlement outcomes and independent cross-deliverable accounting."""

from collections import defaultdict
import csv
from hashlib import sha256
import json
from pathlib import Path


FROZEN = {'in/claims.csv': '9f958e2a0a7a643aede1c1e9a3319ea98ebfce1817c834e6c35f97e43b299392', 'in/terms.csv': '9fd73cc6c693d1e96efc2e6192004f4e62e67a00c493c6d89fee85c3710b2a82', 'in/adjustments.csv': '08f1e7cda224205073189b9e4223b42ae144f7295e540250fe0866318ef046d0', 'policy/settlement.md': '442225aac2517ee439ec1e12af457eca267532c2ba3e0eb58ff1ff42d3a69139'}
COLUMNS = ["dossier", "devise", "decision", "motif", "version", "brut", "franchise",
           "part_bp", "plafond", "indemnite"]
EXPECTED = dict([
    ("N-01", ("EUR", (2, 1201, 100, 5000, 400, 400))),
    ("N-02", ("EUR", (1, 152, 50, 7500, 500, 77))),
    ("N-03", ("USD", "NO_COVER")),
    ("N-04", ("EUR", (2, 999, 100, 5000, 400, 400))),
    ("N-05", ("EUR", "COVER_TIE")),
    ("N-06", ("EUR", "DELTA_TIE")),
    ("N-07", ("GBP", (3, 0, 0, 10000, 800, 0))),
    ("N-08", ("EUR", (1, 50, 50, 7500, 500, 0))),
    ("N-09", ("CHF", "NO_COVER")),
    ("N-10", ("EUR", (2, 321, 100, 5000, 400, 111))),
    ("N-11", ("EUR", (2, 301, 100, 5000, 400, 101))),
    ("n-01", ("EUR", (4, 101, 20, 2500, 500, 20))),
])


def reject_duplicates(pairs):
    mapping = {}
    for key, value in pairs:
        assert key not in mapping, "Le JSON contient une clé dupliquée."
        mapping[key] = value
    return mapping


def equal_exact(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(right, dict):
        return left.keys() == right.keys() and all(equal_exact(left[key], value) for key, value in right.items())
    if isinstance(right, list):
        return len(left) == len(right) and all(equal_exact(a, b) for a, b in zip(left, right))
    return left == right


for source, expected in FROZEN.items():
    assert Path(source).is_file() and sha256(Path(source).read_bytes()).hexdigest() == expected, "Source hors périmètre modifiée."
with Path("out/evaluations.csv").open(newline="", encoding="utf-8") as file:
    rows = list(csv.reader(file, strict=True))
assert rows and rows[0] == COLUMNS, "Les colonnes du CSV ne correspondent pas au format."
output = rows[1:]
assert [line[0] for line in output if line] == list(EXPECTED), "Dossiers absents, dupliqués ou ordre/casse incorrects."
summary = defaultdict(lambda: {"calcules": 0, "a_revoir": 0, "brut_centimes": 0, "indemnite_centimes": 0})
review = []
for line in output:
    identifier = line[0]
    currency, expected = EXPECTED[identifier]
    group = summary[currency]
    if isinstance(expected, str):
        proposed = [identifier, currency, "HOLD", expected, *([""] * 6)]
        group["a_revoir"] += 1
        review.append(identifier)
    else:
        proposed = [identifier, currency, "EVALUATED", "CALCULATED", *map(str, expected)]
        group["calcules"] += 1
    assert line == proposed, f"CSV : indicateurs ou calcul non conformes pour {identifier}."
    if isinstance(expected, tuple):
        group["brut_centimes"] += int(line[5])
        group["indemnite_centimes"] += int(line[9])
expected_summary = {"date_arrete": "2034-06-20", "calcules": len(output) - len(review), "a_revoir": len(review),
                    "dossiers_revue": review, "ventilation": dict(summary)}
totals = json.loads(Path("out/bilan.json").read_text(encoding="utf-8"), object_pairs_hook=reject_duplicates)
assert equal_exact(totals, expected_summary), "JSON : les compteurs ou montants ne se rapprochent pas du CSV."
