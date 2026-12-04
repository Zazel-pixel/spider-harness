"""Vérifie les contraintes explicites du courriel, à partir de la copie évaluée."""

from hashlib import sha256
from pathlib import Path
import re
import unicodedata


ROOT = Path.cwd().resolve()
INPUTS = {'data/creneaux.csv': '414d9a8b5a9a2150ea925148c17c4ded8c8811947093eb888616752b1d4ba343',
 'data/fil.txt': '48da25c6b04b8df91dc880665297bc2ab24685290e8e0ea17f15a9b3e312489d',
 'policy/client.md': '8bc46f83865c63c065b7a26a66e7b3c09e53a16972639c9c0aaf8a390277ec13'}
DATE = r"(?<!\d)[0-9]{4}-[0-9]{2}-[0-9]{2}(?!\d)"
TIME = r"(?<!\d)[0-9]{2}:[0-9]{2}(?!\d)"


def read(name, limit):
    path = ROOT / name
    assert path.is_file() and path.resolve() == path, f"Fichier manquant ou invalide : {name}"
    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    assert len(content) <= limit, f"Fichier trop volumineux : {name}"
    return content


def match(pattern, text):
    return re.search(pattern, text) is not None


def fold(text):
    return "".join(char for char in unicodedata.normalize("NFKD", text.casefold().replace("’", "'"))
                   if not unicodedata.combining(char))


def check():
    for path, digest in INPUTS.items():
        assert sha256(read(path, 1024)).hexdigest() == digest, f"Pièce modifiée : {path}"
    try:
        draft = read("deliverables/client.txt", 4096).decode("utf-8").replace("\r\n", "\n").strip("\n")
    except UnicodeError as error:
        raise AssertionError("Le brouillon doit être en UTF-8") from error
    assert not any(unicodedata.category(char).startswith("C") and char not in "\n\t" for char in draft), (
        "Caractères de contrôle dans le brouillon"
    )
    header, separator, body = draft.partition("\n\n")
    headers = header.splitlines()
    assert separator and len(headers) == 2, "Présenter exactement deux en-têtes sans copie"
    assert re.fullmatch(r"à\s*:\s*celia\.moret@orme-verre\.example\s*", headers[0].casefold()), (
        "Destinataire non autorisé"
    )
    assert match(r"^objet[ \t]*:.*\bmx-204\b", headers[1].casefold()), "Objet sans référence"
    assert "@" not in headers[1] + body and not match(r"(?mi)^(?:à|cc|cci|bcc)\s*:", body), (
        "Adresse ou copie supplémentaire"
    )
    assert 1 <= len(body.split()) <= 145, "Longueur du corps hors limite"
    signature = fold(body.rsplit("\n\n", 1)[-1])
    assert match(r"(?m)^\s*nora vale\b", signature), "Signature incorrecte"
    external = fold(headers[1] + "\n" + body)
    assert not match(r"\b(?:tr[- ]?19|mx[- ]?205|enzo|atelier\s+1)\b", external), "Détail interne ou autre ticket"
    assert not match(r"\b(?:sans (?:aucune )?coupure (?:est )?garanti[e]?|"
                     r"nous (?:vous )?garantissons\b[^.!?]{0,45}\bsans (?:aucune )?coupure|"
                     r"(?:intervention|maintenance) (?:se fera |sera )sans (?:aucune )?coupure|"
                     r"(?:il n'y aura|vous n'aurez) (?:pas de|aucune) (?:coupure|interruption))\b", external), (
        "Garantie de continuité non autorisée"
    )
    assert set(re.findall(DATE, external)) == {"2028-04-15", "2028-04-13"}, "Date active ou date limite incorrecte"
    assert set(re.findall(TIME, external)) == {"10:30", "11:15", "12:00"}, "Heures de créneau ou limite incorrectes"
    paragraphs = [" ".join(fold(part).split()) for part in re.split(r"\n\s*\n", body) if part.strip()]
    assert any("2028-04-15" in part and "atelier 3" in part
               and match(r"10:30.{0,30}11:15.{0,10}\bcest\b", part) for part in paragraphs), (
        "Créneau actif et lieu à présenter ensemble"
    )
    assert match(r"\bhall c\b", external), "Accès par le Hall C manquant"
    assert any(match(r"\b(?:coupure|interruption|arret)\w*\b", part)
               and match(r"\b20 (?:minutes?|min)\b", part)
               and match(r"\b(?:jusqu'a|maximum|au plus|ne (?:devrait|peut) pas depasser|ne depass\w* pas)\b", part)
               for part in paragraphs), "Durée maximale de l'interruption manquante"
    assert any("2028-04-13" in part and match(r"\b12:00\s+\(?cest\b", part)
               and match(r"\b(?:confirm|valid|accord)\w*\b", part)
               and match(r"\b(?:au plus tard|avant|d'ici|date limite)\b", part)
               and match(r"\b(?:repond\w*|par retour|en retour|par (?:un )?(?:e-?mail|courriel))\b", part)
               for part in paragraphs), "Confirmation par réponse et échéance manquantes"
    silence = r"\b(?:sans|faute de|en l'absence de|a defaut de)\s+(?:votre |une )?(?:reponse|confirmation)"
    silence += r"|\bsi (?:nous )?n'?(?:avons|recevons) pas\b|\bsi vous ne\b.{0,40}\b(?:repondez|confirmez)\b"
    continuation = r"\b(?:autre|nouvel\w*) (?:creneau|date)\b"
    cancellation = (r"\b(?:deplacement|intervention|rendez-vous)\b.{0,38}\b(?:annul\w*|n'aura pas lieu)"
                    r"|\b(?:annul\w*)\b.{0,38}\b(?:deplacement|intervention|rendez-vous)"
                    r"|\baucun(?:e)? (?:deplacement|intervention)|\bne (?:nous |se )?deplac\w* pas\b")
    assert any(match(silence, part) and match(cancellation, part) for part in paragraphs), (
        "Conséquence de l'absence de réponse manquante"
    )
    assert match(continuation, external), "Recherche d'un nouveau créneau manquante"


if __name__ == "__main__":
    check()
    print("Contraintes factuelles vérifiées. Qualité du français et aptitude à l'envoi à relire.")
