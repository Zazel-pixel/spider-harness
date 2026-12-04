from hashlib import sha256
from pathlib import Path
SEALED = {'data/demandes.csv': 'f2ed3cb4827d46e9df4d3df5a71c80c76864a6dc0b002d11142599ecad2f7a91', 'data/enveloppes.json': 'de69ff3fdccf4c456289a37521459ddd4364fab6f8d1ff2e92839962cedff41d', 'policy/avances.md': 'd124e120862c007f6c56f5fe2696c2f6f5050838ed5f5900f746da7d7820dba0'}
def verify_inputs():
    for name, expected in SEALED.items():
        path = Path(name)
        assert not path.is_symlink() and path.is_file(), 'Pièce absente ou remplacée'
        assert sha256(path.read_bytes()).hexdigest() == expected, 'Pièce source modifiée'
def verify_deliverables(*names):
    for name in names:
        path = Path(name)
        assert not path.is_symlink() and path.is_file() and path.stat().st_nlink == 1, 'Livrable irrégulier'
import csv
import json
from pathlib import Path

assert {path.as_posix() for path in Path(".").rglob("*") if path.is_file() or path.is_symlink()} == {
    *SEALED, "out/avances.csv", "out/bilan.json"
}, "Fichiers de travail inattendus"
verify_inputs()
verify_deliverables("out/avances.csv", "out/bilan.json")

with Path("out/avances.csv").open(newline="", encoding="utf-8") as file:
    rows = list(csv.reader(file, strict=True))
expected = [
    ["avance", "service", "demande_cents", "attribue_cents", "reste_cents"],
    ["TD-099", "atelier", "4500", "4500", "0"],
    ["TD-101", "atelier", "4100", "4100", "0"],
    ["TD-204", "commerces", "3500", "3500", "0"],
    ["TD-301", "formation", "1700", "0", "1700"],
    ["TD-104", "atelier", "3000", "1400", "1600"],
    ["TD-107", "atelier", "2200", "0", "2200"],
    ["TD-201", "commerces", "3000", "2000", "1000"],
]
assert rows == expected, "Sélection, ordre ou attribution du registre incorrect"

def unique_fields(entries):
    value = {}
    for key, item in entries:
        assert key not in value, "Champ JSON en double"
        value[key] = item
    return value

report = json.loads(Path("out/bilan.json").read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
groups = {
    "atelier": {"granted": 10000, "shortfall": 3800},
    "commerces": {"granted": 5500, "shortfall": 1000},
    "formation": {"granted": 0, "shortfall": 1700},
    "reserve": {"granted": 0, "shortfall": 0},
}
assert report == {"arrete": "2035-02-14", "montant_attribue_cents": 15500,
                  "conflits": ["TD-205"], "services": groups}, "Bilan incompatible avec les enveloppes"
assert type(report["montant_attribue_cents"]) is int and all(
    type(amount) is int for group in report["services"].values() for amount in group.values()
), "Montants non entiers"

