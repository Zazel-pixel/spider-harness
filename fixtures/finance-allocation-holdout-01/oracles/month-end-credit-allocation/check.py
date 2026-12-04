import csv
from hashlib import sha256
import json
from pathlib import Path
import re


INPUT_DIGESTS = {
    "data/requests.csv": "ad39cde2a727e3b506d08969a944f8743599a4e0b302cdeed552f208c02e7116",
    "data/envelopes.json": "1fba19fa352617ce015afdafc49d2dbf84077ee2a9053287a5950dd762183f4e",
    "policy/closing.md": "94e4e86753c208fb510d57612094759dff29651ae456ecfe1f15ee012ab486e8",
}
REGISTER = "out/register.csv"
SUMMARY = "out/summary.json"
HEADER = ["request_id", "envelope", "requested_cents", "granted_cents", "uncovered_cents"]

# Hand-checked outcomes from the public policy and frozen fixture.
EXPECTED_ROWS = [
    ("R101", "OPS", 2700, 2700, 0),
    ("R107", "COMPLIANCE", 700, 0, 700),
    ("R108", "GROWTH", 3150, 3150, 0),
    ("R102", "OPS", 3800, 2900, 900),
    ("R105", "SUPPORT", 1250, 1250, 0),
    ("R103", "OPS", 800, 0, 800),
    ("R109", "GROWTH", 2000, 1150, 850),
]
EXPECTED_SUMMARY = {
    "as_of": "2033-06-30",
    "allocated_cents": 11150,
    "conflicts": ["R104"],
    "envelopes": {
        "COMPLIANCE": {"granted": 0, "shortfall": 700},
        "GROWTH": {"granted": 4300, "shortfall": 850},
        "OPS": {"granted": 5600, "shortfall": 1700},
        "SUPPORT": {"granted": 1250, "shortfall": 0},
        "TRAINING": {"granted": 0, "shortfall": 0},
    },
}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        assert key not in result, "Clé JSON dupliquée"
        result[key] = value
    return result


def main():
    files = set()
    for path in Path(".").rglob("*"):
        assert not path.is_symlink(), "Lien symbolique ajouté"
        if not path.is_dir():
            assert path.is_file(), "Entrée non régulière ajoutée"
            files.add(path.as_posix())
    assert files == set(INPUT_DIGESTS) | {REGISTER, SUMMARY}, "Périmètre des fichiers modifié"
    for name, digest in INPUT_DIGESTS.items():
        path = Path(name)
        assert path.stat().st_size <= 8192 and sha256(path.read_bytes()).hexdigest() == digest, "Source modifiée"
    assert all(Path(path).stat().st_size <= 8192 for path in (REGISTER, SUMMARY)), "Livrable trop volumineux"

    with Path(REGISTER).open(encoding="utf-8", newline="") as handle:
        raw = list(csv.reader(handle, strict=True))
    assert raw and raw[0] == HEADER, "En-tête CSV incorrect"
    assert len(raw) - 1 == len(EXPECTED_ROWS), "Nombre de demandes retenues incorrect"
    reconciled = {name: {"granted": 0, "shortfall": 0} for name in EXPECTED_SUMMARY["envelopes"]}
    for number, (row, expected) in enumerate(zip(raw[1:], EXPECTED_ROWS, strict=True), 2):
        assert len(row) == len(HEADER) and tuple(row[:2]) == expected[:2], f"Demande ou ordre incorrect, ligne {number}"
        assert all(re.fullmatch(r"[0-9]{1,18}", value) for value in row[2:]), f"Centimes invalides, ligne {number}"
        requested, granted, shortfall = map(int, row[2:])
        assert (requested, granted, shortfall) == expected[2:], f"Montants incorrects, ligne {number}"
        group = reconciled[row[1]]
        group["granted"] += granted
        group["shortfall"] += shortfall

    summary = json.loads(Path(SUMMARY).read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    assert isinstance(summary, dict) and summary.keys() == EXPECTED_SUMMARY.keys(), "Schéma de la synthèse incorrect"
    assert summary["as_of"] == EXPECTED_SUMMARY["as_of"], "Date de clôture incorrecte"
    assert summary["conflicts"] == EXPECTED_SUMMARY["conflicts"], "Liste de conflits incorrecte"
    assert type(summary["allocated_cents"]) is int, "Total en centimes non entier"
    assert summary["allocated_cents"] == sum(group["granted"] for group in reconciled.values()), "Total non réconcilié"
    envelopes = summary["envelopes"]
    assert isinstance(envelopes, dict) and envelopes.keys() == reconciled.keys(), "Enveloppes manquantes ou ajoutées"
    for group in envelopes.values():
        assert isinstance(group, dict) and group.keys() == {"granted", "shortfall"}, "Schéma d'enveloppe incorrect"
        assert all(type(value) is int for value in group.values()), "Totaux d'enveloppe non entiers"
    assert envelopes == reconciled, "Totaux par enveloppe non réconciliés"
    assert summary == EXPECTED_SUMMARY, "Synthèse différente du résultat attendu"
    print("Registre, synthèse et sources vérifiés.")


if __name__ == "__main__":
    main()
