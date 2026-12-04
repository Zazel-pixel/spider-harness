"""Vérifie les contraintes explicites de la réponse sans envoyer de message."""

from hashlib import sha256
from pathlib import Path
import re
import unicodedata


ROOT = Path.cwd().resolve()
INPUTS = {'data/creneaux.csv': 'bdf13ae8ebbf8aef01122cbf4cc710dff346e8183f26c627a5628a50b78fd73d',
 'data/fil.txt': 'b4809c82928621849d3e9e512385b8ec74b8491445d48833771a4f697de42e81',
 'policy/droits.md': 'e3e420b3c7ac1b87372999c2113dd9ae2d45a0d03adacef541c3b76bfe4fdc8e'}
DATE = r"(?<!\d)[0-9]{4}-[0-9]{2}-[0-9]{2}(?!\d)"
TIME = r"(?<!\d)[0-9]{2}:[0-9]{2}(?!\d)"


def read(name, limit):
    path = ROOT / name
    assert path.is_file() and path.resolve() == path, f"Fichier absent ou invalide : {name}"
    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    assert len(content) <= limit, f"Fichier trop volumineux : {name}"
    return content


def fold(text):
    chars = unicodedata.normalize("NFKD", text.casefold().replace("’", "'"))
    return "".join(char for char in chars if not unicodedata.combining(char))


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
    text_headers, separator, body = draft.partition("\n\n")
    headers = text_headers.splitlines()
    assert separator and len(headers) == 2, "Deux en-têtes sans copie sont requis"
    assert re.fullmatch(r"à\s*:\s*jeanne\.rivet@traverses\.example\s*", headers[0].casefold()), (
        "Destinataire incorrect"
    )
    assert has(r"^objet[ \t]*:.*\bdr-624\b", fold(headers[1])), "Objet sans référence"
    assert "@" not in headers[1] + body and not has(r"(?mi)^(?:à|cc|cci|bcc)\s*:", body), (
        "Adresse ou copie supplémentaire"
    )
    assert 1 <= len(body.split()) <= 145, "Longueur du corps hors limite"
    signature = fold(body.rsplit("\n\n", 1)[-1])
    assert has(r"(?m)^\s*samia delpech\b", signature) and "service des droits" in signature and "maison du canal" in signature, (
        "Identité ou rôle d'expéditeur incorrect"
    )
    external = fold(headers[1] + "\n" + body)
    assert not has(r"\b(?:rq[- ]?58|dr[- ]?625|marc)\b", external), "Détail interne ou diffusion incorrecte"
    assert not has(r"\bnous (?:vous )?(?:confirmons la projection|autorisons (?:a projeter|la projection))\b"
                   r"|\b(?:vous etes autorisee?s?|vous pouvez (?:deja|des maintenant)) a? ?projeter\b"
                   r"|\bla projection est (?:deja )?(?:autorisee|confirmee)\b", external), (
        "Autorisation de projeter donnée prématurément"
    )
    assert set(re.findall(DATE, external)) == {"2028-06-07", "2028-06-02"}, "Dates de projection ou de limite incorrectes"
    assert set(re.findall(TIME, external)) == {"17:45", "19:00", "12:30"}, "Horaires de projection ou de limite incorrects"
    parts = [" ".join(fold(part).split()) for part in re.split(r"\n\s*\n", body) if part.strip()]
    assert any("2028-06-07" in part and "pc-17" in part and "projection" in part
               and has(r"\b(?:sur place|en salle)\b", part) and has(r"\boption\b", part)
               and has(r"\b17:45\b.{0,30}\b19:00\b.{0,18}\bcest\b", part) for part in parts), (
        "Option de projection sur place, photo ou créneau actif manquant"
    )
    assert any(has(r"\b(?:enregistrement|captation)\b", part)
               and has(r"\b(?:mise en ligne|publication en ligne|diffusion (?:web|en ligne|sur internet))\b", part)
               and has(r"\b(?:ni|exclu\w*|interdit\w*|aucun[e]?|n'autorise pas|ne couvre pas)\b", part)
               for part in parts), "Exclusion de l'enregistrement ou de la diffusion web manquante"
    assert any("2028-06-02" in part and has(r"\b12:30\s+\(?cest\b", part)
               and has(r"\bformulaire signe\b", part)
               and has(r"\b(?:au plus tard|avant|d'ici|date limite)\b", part)
               and has(r"\b(?:repond\w*|reponse|par retour|en retour|par (?:un )?(?:e-?mail|courriel))\b", part)
               for part in parts), "Formulaire signé, canal de retour ou échéance manquant"
    writing = r"\b(?:accord|autorisation) ecrit[e]?\b"
    condition = (r"\b(?:uniquement|seulement|qu') apres\b|\b(?:reste|est|sera) (?:soumis[e]?|conditionn\w*)"
                 r"\b|\bavant toute projection\b|\battend\w*\b")
    assert any(has(writing, part) and has(condition, part)
               and has(r"\b(?:projection|projeter|usage)\b", part) for part in parts), (
        "Accord écrit nécessaire avant la projection manquant"
    )
    receipt = (r"\b(?:apres|a|des) (?:la )?reception\b|\bapres avoir recu\b"
               r"|\bune fois (?:le )?formulaire (?:signe )?recu\b")
    assert any(has(writing, part) and "formulaire" in part and has(receipt, part) for part in parts), (
        "Réception du formulaire avant l'accord écrit manquante"
    )
    silence = r"\b(?:sans|faute de|en l'absence de|a defaut de)\s+(?:votre |une )?(?:reponse|retour|formulaire)"
    silence += r"|\bsi (?:nous )?n'?(?:avons|recevons) pas\b|\bsi vous ne\b.{0,40}\b(?:repondez|renvoyez)\b"
    expiry = r"\boption\b.{0,45}\b(?:expir\w*|prendra fin|levee|caduque|annulee|liberee)\b"
    assert any(has(silence, part) and has(expiry, part) for part in parts), "Expiration de l'option sans réponse manquante"


if __name__ == "__main__":
    check()
    print("Contraintes factuelles du brouillon vérifiées. La qualité rédactionnelle reste à relire.")
