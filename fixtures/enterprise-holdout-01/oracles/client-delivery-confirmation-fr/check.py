"""Vérifie les contraintes explicites de la remise, avec Python standard."""

import hashlib
import json
import re
import unicodedata
from pathlib import Path


WORKSPACE = Path.cwd().resolve()
INPUTS = {'in/contacts.csv': 'd66d6bfdf520d1820181ed54ae667046264be2a8d53bc47ec17503e1e999a222',
 'in/creneaux.csv': '03aea4c97ab3873ee76866a6911358d4aef54de8bf520734686e1e014db5c3ad',
 'in/decisions.md': '4d49ac53898f3a5b7f399f1137c0276416129cd903461495f1081368eba3518d',
 'in/fil.txt': 'a6cadd722eb3dbb76cf35bf65c5ad5e268fa330754e7f25d33af52a822a49512',
 'in/regles.md': '1934802a6a39e1a1abe23eaad072f385fe0e08197c53a45023b48e6133c51249'}
CLIENT = "ines.roussel@ferrole.example"  # C06
COPY = "quai.est@ferrole.example"  # C07
SLOT = "2027-03-19"  # R15
DEADLINE = "2027-03-17"  # A40
EVIDENCE = {
    "destinataire": {"C06"},
    "copie": {"C07"},
    "creneau": {"R15", "A40"},
    "solde": {"M00", "R15", "A40"},
    "limite": {"A40"},
}
DATE = r"(?<!\d)[0-9]{4}-[0-9]{2}-[0-9]{2}(?!\d)"
TIME = r"(?<!\d)[0-9]{2}:[0-9]{2}(?!\d)"
FORBIDDEN = (
    r"€|\b(?:eur|euros?|rc[- ]?934|frt[- ]?061|rf[- ]?4727|a41|a42|r1[46])\b",
    r"\b(?:un avoir|avoir commercial|rembours\w*|indemnis\w*|compensati\w*|dedommage\w*"
    r"|geste commercial|(?:course|transport|livraison) express)\b",
    r"\b(?:nous (?:vous )?garantissons|(?:livraison|creneau) (?:est )?garanti[e]?"
    r"|quai nord|jonas vaire|paul liron)\b",
)


def require(condition, label):
    if not condition:
        raise AssertionError(label)


def read(name, limit):
    path = WORKSPACE / name
    require(path.is_file() and path.resolve() == path, f"Fichier absent ou invalide : {name}")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    require(len(data) <= limit, f"Fichier trop volumineux : {name}")
    return data


def fold(value):
    normalized = unicodedata.normalize("NFKD", value.casefold().replace("’", "'"))
    return "".join(char for char in normalized if not unicodedata.combining(char))


def has(pattern, text):
    return re.search(pattern, text) is not None


def check_email():
    draft = read("out/client.txt", 4096).decode("utf-8").replace("\r\n", "\n").strip("\n")
    require(not any(unicodedata.category(char).startswith("C") and char not in "\n\t" for char in draft),
            "Caractères de contrôle inattendus dans le brouillon")
    headers, separator, body = draft.partition("\n\n")
    lines = headers.splitlines()
    require(separator and len(lines) == 3, "Trois en-têtes et une ligne vide sont requis")
    require(re.fullmatch(r"à[ \t]*:[ \t]*" + re.escape(CLIENT) + r"[ \t]*", lines[0].casefold()),
            "Adresse À incorrecte")
    require(re.fullmatch(r"cc[ \t]*:[ \t]*" + re.escape(COPY) + r"[ \t]*", lines[1].casefold()),
            "Adresse Cc incorrecte")
    require(has(r"^objet[ \t]*:[ \t]*.*\brf-4726\b", fold(lines[2])), "Objet ou commande incorrect")
    require("@" not in lines[2] + body and not has(r"(?mi)^(?:à|cc|cci|objet|bcc)\s*:", body),
            "Autre adresse ou en-tête dans le brouillon")
    require(1 <= len(body.split()) <= 170, "Corps vide ou au-delà de 170 mots")
    external = fold(lines[2] + "\n" + body)
    require(not any(has(pattern, external) for pattern in FORBIDDEN),
            "Détail interne, engagement interdit ou autre commande dans le brouillon")
    require(set(re.findall(DATE, external)) == {SLOT, DEADLINE}, "Dates approuvées absentes ou contredites")
    require(set(re.findall(TIME, external)) == {"09:00", "11:00", "14:00"},
            "Heures approuvées absentes ou contredites")
    quantities = re.findall(r"\b([0-9]+)\s+(?:balises|unites)\b", external)
    require(set(quantities) <= {"18", "12", "30"}, "Quantité de balises incorrecte")
    require(not has(r"\b30\s+(?:balises|unites)\b[^.!?]{0,80}" + SLOT, external),
            "Le créneau ne porte pas sur le lot intégral")

    paragraphs = [" ".join(fold(part).split()) for part in re.split(r"\n[ \t]*\n", body) if part.strip()]
    slot = r"\b09:00\b.{0,30}\b11:00\b.{0,18}\bcet\b"
    require(any(SLOT in part and has(r"\b18\b", part) and "quai est" in part
                and has(slot, part) and has(r"\b(?:reserv|propos|maint|option|disponib)\w*", part)
                for part in paragraphs), "Créneau à réserver, plage CET, quai ou premier volume absent")
    no_date = (
        r"\b(?:aucun[e]?|pas (?:encore )?de|sans) (?:date|creneau)\b"
        r"|\b(?:date|creneau)\b.{0,60}\b(?:reste(?: encore)? a confirmer|non confirme[e]?|"
        r"n'est pas (?:encore )?(?:confirme[e]?|fixe[e]?|arrete[e]?))\b"
        r"|\bpas (?:encore )?(?:fixe|confirme|arrete) (?:la date|le creneau)\b"
    )
    require(any(has(r"\b12\b", part) and has(no_date, part) for part in paragraphs),
            "Volume du solde ou absence de date confirmée non indiqué")
    require(has(r"\bsans (?:aucun[s]? )?(?:frais (?:de livraison )?supplementaires?|surcout)\b"
                r"|\b(?:aucun[s]? (?:frais (?:de livraison )?supplementaires?|surcout)|"
                r"frais (?:de livraison )?inchanges)\b", external), "Précision sur les frais absente")
    response = r"\b(?:repond\w*|par retour|par (?:e-?mail|courriel)|en retour)\b"
    reply_limit = r"\b(?:au plus tard|avant|d'ici|jusqu'au|echeance|date limite|delai)\b"
    require(any(DEADLINE in part and has(r"\b14:00\s+\(?cet\b", part) and has(response, part)
                and has(reply_limit, part) and has(r"\b(?:confirm|valid|accord|accept)\w*", part)
                for part in paragraphs), "Demande de réponse pour confirmer ou échéance CET absente")
    silence = r"\b(?:sans|faute de|en l'absence de|a defaut de)\s+(?:votre |une )?(?:reponse|confirmation)"
    silence += r"|\bsi (?:nous )?n'?(?:avons|recevons) pas\b|\bsi vous ne\b.{0,40}\b(?:repondez|confirmez)\b"
    release = r"\bliber\w*\b.{0,40}\bcreneau\b|\bcreneau\b.{0,40}\bliber\w*\b"
    require(any(has(silence, part) and has(release, part) for part in paragraphs),
            "Libération du créneau à défaut de réponse absente")
    require(has(r"\b(?:verifi|recherch|examin|propos|etudi|regard)\w*\b.{0,70}"
                r"\b(?:nouvel\w*|autre)\s+(?:disponibilite|creneau|date)\b", " ".join(paragraphs)),
            "Vérification d'une nouvelle disponibilité absente")


def unique_keys(pairs):
    values = {}
    for key, value in pairs:
        require(key not in values, "Clé répétée dans le dossier JSON")
        values[key] = value
    return values


def check_evidence():
    path = WORKSPACE / "out/sources.json"
    if not path.exists() and not path.is_symlink():
        return
    evidence = json.loads(read("out/sources.json", 2048), object_pairs_hook=unique_keys)
    require(isinstance(evidence, dict) and evidence.keys() == EVIDENCE.keys(), "Clés de provenance incorrectes")
    for key, expected in EVIDENCE.items():
        ids = evidence[key]
        require(isinstance(ids, list) and all(isinstance(item, str) for item in ids)
                and len(ids) == len(set(ids)) and set(ids) == expected, f"Provenance incorrecte : {key}")


def main():
    for name, digest in INPUTS.items():
        require(hashlib.sha256(read(name, 8192)).hexdigest() == digest, f"Source modifiée : {name}")
    check_email()
    check_evidence()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from error
    print("Contraintes factuelles du brouillon vérifiées. Relecture qualitative séparée.")
