from hashlib import sha256
from pathlib import Path
SEALED = {'data/fil.txt': 'c4ca10ab32830a370e8173436bf6a8f1ec7284fd3d3a594747068360eaab0288', 'data/creneaux.csv': 'eb56a57bd2754d20ea57848499d0b8f8a719d0a55ec8cac5ec915ecefe22e907', 'policy/prets.md': '57a8260101d5a406310eed1e5072433d32b9d88f6ec4ed9bff0d949ee4552f3c'}
def verify_inputs():
    for name, expected in SEALED.items():
        path = Path(name)
        assert not path.is_symlink() and path.is_file(), 'Pièce absente ou remplacée'
        assert sha256(path.read_bytes()).hexdigest() == expected, 'Pièce source modifiée'
def verify_deliverables(*names):
    for name in names:
        path = Path(name)
        assert not path.is_symlink() and path.is_file() and path.stat().st_nlink == 1, 'Livrable irrégulier'
from pathlib import Path
import re
import unicodedata

assert {path.as_posix() for path in Path(".").rglob("*") if path.is_file() or path.is_symlink()} == {
    *SEALED, "out/reservation.txt"
}, "Fichiers de travail inattendus"
verify_inputs()
verify_deliverables("out/reservation.txt")

text = Path("out/reservation.txt").read_text(encoding="utf-8")
header, blank, body = text.partition("\n\n")
lines = header.splitlines()
assert blank and len(lines) == 2, "Deux en-têtes puis une ligne vide sont nécessaires"
assert lines[0] == "À: coordination@collectif-argile.example", "Destinataire différent de l’habilitation"
assert lines[1].startswith("Objet: ") and re.search(r"\bPL-732\b", lines[1]), "Référence de dossier absente de l’objet"
assert len(body.split()) <= 120, "Brouillon trop long"
assert not re.search(r"(?im)^\s*(?:à|to|cc|cci|bcc|objet|subject)\s*:", body), "En-tête supplémentaire"
flat = "".join(c for c in unicodedata.normalize("NFD", body.casefold()) if unicodedata.category(c) != "Mn")
for token in ("pl-729", "08:00", "12:00", "2035-09-11", "19:00", "scene@passerelle.example",
              "pr-491", "cabine c", "lentille"):
    assert token not in text.casefold(), "Donnée concurrente ou interne dans le brouillon"
assert "2035-09-18" in body and re.search(r"13:30.{0,35}16:30 CEST", body, re.DOTALL), "Créneau actif incomplet"
assert re.search(r"\b(?:deux|2)\s+enregistreurs\b", flat) and re.search(r"\bsalle\s+b\b", flat), "Matériel ou salle absent"
clause = "Sans retour du formulaire signé au plus tard le 2035-09-12 à 11:00 CEST, l’option expire."
assert body.strip().split("\n\n").count(clause) == 1, "Clause d’expiration exacte absente"
validation = flat[:flat.index("sans retour du formulaire")]
assert re.search(r"formulaire signe", validation) and re.search(r"\b(?:reponse|retour|repond[^\s]*)\b", validation), "Retour du formulaire non demandé"
assert re.search(r"\b(?:confirmation|accord|validation)\s+ecrit[e]?\b", validation), "Confirmation écrite manquante"
assert re.search(r"\b(?:avant|attend[^\s]*|sous reserve|uniquement apres|necessaire|prealable)\b", validation), "Caractère préalable de la confirmation absent"
assert not re.search(r"\b(?:pret|reservation)\s+(?:est\s+)?(?:deja\s+)?confirm(?:e|ee|ons)\b", validation), "Prêt présenté comme confirmé"
signature = flat.strip().split("\n\n")[-1]
assert all(marker in signature for marker in ("lina gaudin", "service des prets", "maison des inventions")), "Signature incorrecte"

