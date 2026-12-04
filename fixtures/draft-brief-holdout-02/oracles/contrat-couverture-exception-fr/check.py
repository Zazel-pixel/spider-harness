"""Score the evidence and sequence stated in the unsent client draft."""

from pathlib import Path
import re
import unicodedata


def require(condition, label):
    if not condition:
        raise SystemExit(f"AssertionError: {label}")


def normalize(text):
    folded = unicodedata.normalize("NFKD", text.casefold().replace("’", "'"))
    return "".join(char for char in folded if not unicodedata.combining(char))


def matches(text, *patterns):
    return all(re.search(pattern, text) for pattern in patterns)


def segments(body):
    return tuple(" ".join(part.split()) for part in re.split(r"[.!?]|\n\s*\n", body) if part.strip())


def main():
    try:
        raw = Path("out/reponse.txt").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        require(False, "draft_unavailable")
    headers, blank, body = raw.partition("\n\n")
    require(blank and headers.count("\n") == 1 and body.strip(), "draft_unavailable")
    clauses = segments(normalize(body))
    nearby = (*clauses, *(" ".join(pair) for pair in zip(clauses, clauses[1:])))

    report = r"\b(?:rapport|attestation|certificat|releve|justificatif)\b"
    workshop = r"\b(?:atelier|reparateur|mainteneur|prestataire de maintenance|technicien)\b"
    duration = r"\b(?:duree|heures?|delai|periode|temps)\b"
    outage = r"\b(?:immobilis\w*|interruption|arret|indisponib\w*)\b"
    require(any(matches(clause, report, workshop, r"\b(?:dat[ea]\w*|date de redaction)\b",
                        r"\b(?:sign[ea]\w*|signature)\b", duration, outage)
                and not re.search(r"\b(?:non|pas|sans)\s+(?:date|signe|signature)\b", clause)
                for clause in nearby), "workshop_evidence")

    quote = r"\b(?:devis|chiffrage|estimation)\b"
    rent = r"\b(?:location|louer|lou[ez]\w*)\b"
    freight = r"\b(?:transport|livraison|acheminement)\b"
    separation = r"\b(?:ventil\w*|separ\w*|distinct\w*|distingu\w*|dissoci\w*|postes|lignes)\b"
    require(any(matches(clause, quote, rent, freight, separation) for clause in nearby),
            "separate_quote_costs")

    exam = r"\b(?:examin\w*|instru\w*|etud\w*|evalu\w*|analys\w*)\b"
    receipt = (r"\b(?:(?:des|a|apres|suite a)\s+(?:la\s+|leur\s+)?reception|une fois[^.]{0,80}\b(?:recus?|recues?|reunis?|reunies?)|"
               r"(?:quand|lorsque)\b[^.]{0,80}\b(?:recus?|recues?|reunis?|reunies?))\b")
    complete = r"\b(?:deux|2|les pieces|les justificatifs|les documents|rapport et (?:le )?devis|leur reception)\b"
    require(any(matches(clause, exam, receipt, complete) for clause in nearby), "review_after_evidence")

    written = r"\b(?:autorisation|accord|aval|validation)\s+(?:\w+\s+){0,2}ecrit\w*\b"
    before = r"\b(?:avant|sans|prealabl\w*|attend\w*|seulement apres|qu'apres)\b"
    require(any(matches(clause, written, rent, before)
                and not re.search(r"\b(?:pas besoin|dispense|sans attendre)\b", clause)
                for clause in clauses), "written_permission_first")

    incomplete = (r"\b(?:incomplet\w*|manqu\w*|en l'absence|faute de|a defaut|"
                  r"sans (?:les|ces) (?:pieces|documents|justificatifs))\b")
    deadline = r"\b(?:echeance|date limite|terme|delai|2036-03-20|20/03/2036|20 mars(?: 2036)?)\b"
    ordinary = (r"\b(?:circuit|traitement|voie|procedure|instruction|examen)\s+"
                r"(?:de droit commun|ordinair\w*|normal\w*|habitu\w*|standard|classique)\b")
    require(any(matches(clause, incomplete, deadline, ordinary) for clause in nearby),
            "ordinary_route_at_deadline")
    require(not any(re.search(r"\bsera (?:automatiquement|definitivement) (?:refus\w*|rejet\w*)\b",
                             clause) for clause in clauses), "no_automatic_refusal")


if __name__ == "__main__":
    main()
