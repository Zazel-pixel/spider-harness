"""Vérifie les contraintes explicites de la correction d'attestation."""

from hashlib import sha256
from pathlib import Path
import re
import unicodedata


ROOT = Path.cwd().resolve()
INPUTS = {'data/dossiers.csv': '6cf782943603e82c5973856a6ca624dcea679a66fc5f784bef0ea67dd2e55354',
 'data/fil.txt': 'b7018d5f3f66d6e7edc66a9d54470c832beffaff4e327c4aa9831febddf9557e',
 'policy/attestation.md': 'fac699c3cd4991d40c0f57c9743b4649d08f3e14db190311a1824ab3fb80508a'}
DATE = r"(?<!\d)[0-9]{4}-[0-9]{2}-[0-9]{2}(?!\d)"
TIME = r"(?<!\d)[0-9]{2}:[0-9]{2}(?!\d)"


def read(name, limit):
    path = ROOT / name
    assert path.is_file() and path.resolve() == path, f"Fichier manquant ou invalide : {name}"
    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    assert len(content) <= limit, f"Fichier trop volumineux : {name}"
    return content


def fold(text):
    expanded = unicodedata.normalize("NFKD", text.casefold().replace("’", "'"))
    return "".join(char for char in expanded if not unicodedata.combining(char))


def has(pattern, text):
    return re.search(pattern, text) is not None


def check():
    for path, digest in INPUTS.items():
        assert sha256(read(path, 1024)).hexdigest() == digest, f"Pièce modifiée : {path}"
    try:
        draft = read("deliverables/client.txt", 4096).decode("utf-8").replace("\r\n", "\n").strip("\n")
    except UnicodeError as error:
        raise AssertionError("Brouillon UTF-8 requis") from error
    assert not any(unicodedata.category(char).startswith("C") and char not in "\n\t" for char in draft), (
        "Caractères de contrôle dans le brouillon"
    )
    head, separator, body = draft.partition("\n\n")
    headers = head.splitlines()
    assert separator and len(headers) == 2, "Deux en-têtes sans copie sont requis"
    assert re.fullmatch(r"à\s*:\s*lina\.chen@aube\.example\s*", headers[0].casefold()), "Destinataire non autorisé"
    assert has(r"^objet[ \t]*:.*\bat-317\b", fold(headers[1])), "Objet sans référence"
    assert "@" not in headers[1] + body and not has(r"(?mi)^(?:à|cc|cci|bcc)\s*:", body), (
        "Adresse ou copie supplémentaire"
    )
    assert 1 <= len(body.split()) <= 145, "Longueur du corps hors limite"
    signature = fold(body.rsplit("\n\n", 1)[-1])
    assert has(r"(?m)^\s*maelle leroux\b", signature) and "secretariat" in signature and "atelier verne" in signature, (
        "Expéditeur ou service incorrect"
    )
    external = fold(headers[1] + "\n" + body)
    assert not has(r"\b(?:reussite|scores?|qc[- ]?12|at[- ]?318|salome brun|eric laurent)\b", external), (
        "Résultat non autorisé ou détail interne"
    )
    assert not has(r"\b(?:votre |l')attestation(?: corrigee)? (?:est|a deja ete) (?:prete|emise|envoyee)\b"
                   r"|\b(?:ci-joint|en piece jointe)\b", external), "Émission prématurée de l'attestation"
    assert set(re.findall(DATE, external)) == {"2028-07-18", "2028-07-22"}, "Session ou date limite incorrecte"
    assert set(re.findall(TIME, external)) == {"12:00"}, "Heure limite incorrecte"
    paragraphs = [" ".join(fold(part).split()) for part in re.split(r"\n\s*\n", body) if part.strip()]
    assert any("2028-07-18" in part and "lina chen" in part and has(r"\battestation de presence\b", part)
               for part in paragraphs), "Type d'attestation, session ou nom corrigé manquant"
    assert any("2028-07-22" in part and has(r"\b12:00\s+\(?cest\b", part)
               and has(r"\b(?:confirm|valid|verifi)\w*\b", part)
               and has(r"\b(?:nom|prenom|orthographe)\b", part)
               and has(r"\b(?:au plus tard|avant|d'ici|date limite)\b", part)
               and has(r"\b(?:repond\w*|reponse|par retour|en retour|par (?:un )?(?:e-?mail|courriel))\b", part)
               for part in paragraphs), "Confirmation du nom par retour et échéance requises"
    after_validation = (r"\bapres (?:votre |la )?(?:confirmation|validation|accord)\b"
                        r"|\b(?:confirmation|validation|accord)\b.{0,50}\b(?:necessair\w*|indispensabl\w*|requi\w*)\b"
                        r"|\b(?:attend\w*|uniquement|seulement)\b.{0,48}\b(?:confirmation|validation|accord)\b")
    assert any(has(after_validation, part) and has(r"\b(?:emet\w*|emission|etabl\w*|delivr\w*|attestation)\b", part)
               for part in paragraphs), "Émission après validation non indiquée"
    silence = r"\b(?:sans|faute de|en l'absence de|a defaut de)\s+(?:votre |une )?(?:reponse|retour|confirmation)"
    silence += r"|\bsi (?:nous )?n'?(?:avons|recevons) pas\b|\bsi vous ne\b.{0,40}\b(?:repondez|confirmez)\b"
    assert any(has(silence, part) and has(r"\b(?:dossier|traitement|demande)\b", part)
               and has(r"\b(?:suspend\w*|en attente|mis en pause|interromp\w*)\b", part) for part in paragraphs), (
        "Suspension du dossier sans réponse manquante"
    )


if __name__ == "__main__":
    check()
    print("Contraintes factuelles vérifiées. Qualité rédactionnelle et aptitude à l'envoi à relire.")
