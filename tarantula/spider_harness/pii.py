"""Automatic reversible PII redaction for non-local LLM APIs."""

from __future__ import annotations

import csv
import ipaddress
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

from .config import scrub_secrets

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}\b")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
_CARD_RE = re.compile(r"(?<![A-Za-z0-9_])(?:\d[ \-]?){13,19}(?![A-Za-z0-9_])")
# Visa, Mastercard (51-55 and 2221-2720), American Express, Diners, Discover, JCB, UnionPay, Maestro.
_CARD_PREFIX_RE = re.compile(
    r"^(?:4|5[1-5]|2(?:22[1-9]|2[3-9]\d|[3-6]\d\d|7[01]\d|720)|3[47]|3(?:0[0-5]|[68])|6011|65|64[4-9]|35(?:2[89]|[3-8])|62|5[06-9]|6[3-9])"
)
_US_SSN_RE = re.compile(r"(?<![A-Za-z0-9\-])\d{3}-\d{2}-\d{4}(?![A-Za-z0-9\-])")
_FR_NIR_RE = re.compile(
    r"(?<![A-Za-z0-9])[12]\s?\d{2}\s?(?:0[1-9]|1[0-2]|20|[3-9]\d)\s?(?:\d{2}|2[AB])\s?\d{3}\s?\d{3}\s?\d{2}(?![A-Za-z0-9])"
)
_PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9_.\-])"
    r"(?:\+\d{1,3}[\s.\-]?(?:\(?\d{1,4}\)?[\s.\-]?){2,5}\d{2,4}"
    r"|\(\d{3}\)[\s.\-]?\d{3}[\s.\-]?\d{4}"
    r"|\b0[1-9](?:[\s.\-]?\d{2}){4}\b"
    r"|\b\d{3}-\d{3}-\d{4}\b)"
    r"(?![A-Za-z0-9_.\-])"
)
_IPV4_RE = re.compile(
    r"(?<![A-Za-z0-9_.v])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![A-Za-z0-9_.])"
)
_HOME_PATH_RE = re.compile(
    r"((?:/home/|/Users/|[A-Za-z]:\\Users\\))([A-Za-z0-9._\-]{2,64})(?=[/\\\s\"'`,:;)\]}]|$)"
)
_PLACEHOLDER_RE = re.compile(r"<PII_[A-Z]+_\d+>")

CATEGORIES: tuple[str, ...] = (
    "CUSTOM", "EMAIL", "IBAN", "CARD", "SSN", "PHONE", "IP", "USER", "NAME", "ADDRESS", "BIRTHDATE",
)

MODEL_NOTICE = (
    "Privacy note: before reaching you, personal values in tool results are replaced by placeholders "
    "such as <PII_EMAIL_1> or <PII_NAME_2>. One placeholder always stands for the same real value. "
    "Use placeholders as they are, in tool arguments and in your answer: the harness puts the real "
    "values back, so the tools work and the user reads the real values. A masked value is therefore "
    "not a missing value: do not report it as unavailable. You may say that masking is on. If the "
    "task needs what is inside a masked value (its format, its digits), say which placeholder blocks you."
)

_DATE = (
    r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}"
    r"|\d{1,2}(?:er)?\s+(?:janvier|f[ée]vrier|mars|avril|mai|juin|juillet|ao[uû]t|septembre|octobre|novembre"
    r"|d[ée]cembre|january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{4})"
)
_BIRTH_RE = re.compile(
    r"(?i)\b(?:born(?:\s+on)?|birth\s?(?:day|date)?|date\s+of\s+birth|d\.?o\.?b\.?|n[ée]e?\s+le"
    r"|date\s+de\s+naissance|naissance)\b[^\n\d<]{0,25}(" + _DATE + r")"
)
_ADDRESS_FR_RE = re.compile(
    r"\b\d{1,4}(?:\s?(?:bis|ter))?,?\s+(?i:rue|avenue|boulevard|bd|impasse|chemin|quai|all[ée]e|faubourg)\s+"
    r"[^\n|,;<>()\[\]{}\"=]{2,50}(?:,?\s*\d{5}(?:[ \t]+[A-ZÀ-Ý][\w'’\-]+(?:[ \-][A-ZÀ-Ý][\w'’\-]+){0,3})?)?"
)
_ADDRESS_EN_RE = re.compile(
    r"\b\d{1,5}[A-Za-z]?\s+(?:[A-Z][a-z'’\-]+\s+){1,4}"
    r"(?:Street|Road|Avenue|Lane|Drive|Boulevard|Terrace|Crescent|St\.|Rd\.|Ave\.|Blvd\.)(?![A-Za-z])"
    r"(?:,\s*[A-Z][a-z'’\-]+(?:[ \t][A-Z][a-z'’\-]+){0,2})?(?:,?\s+[A-Z]{2}\s+\d{5}(?:-\d{4})?)?"
)
_HONORIFIC_RE = re.compile(
    r"(?<![\w*/+=.\-])(?:M\.|Mme|Mlle|Mr\.?|Mrs\.?|Ms\.?|Dr\.?|Pr\.|Monsieur|Madame|Mademoiselle)[ \t]"
    r"([A-ZÀ-Ý][a-zà-ÿ'’\-]+(?:[ \t]+[A-ZÀ-Ý][A-Za-zà-ÿ'’\-]+){0,2})"
)
_GIVEN_NAMES = frozenset(
    """
    aaliyah aaron abby abdel abdoulaye abel abigail abraham achille adam adeline adil adriana adriano adrien
    adrienne adèle adélaïde agathe agnieszka agnès ahmed aida aimée aisha akira alain alan alba alban albane albert
    alberto aldo alejandra alejandro aleksandra alessandro alessia alexander alexandra alexandre alexis alfonso
    alfred alice alicia alina aline alison alix aliénor allan alma alois alphonse alvaro amadou amal amanda amandine
    amaury ambre amina amine amélie anastasia anatole anaïs anders andrea andreas andrew andré andrés andy angelica
    angelina angélique anita anja anna anne annie anouk ansel anselme anthony antoine antonia antonin antonio
    apolline ariane armand armelle arnaud arnold arthur arturo astrid aubin aude audrey auguste augustin aurore
    aurélie aurélien axelle aymeric aïcha baptiste barbara barnabé barthélemy basile bastien beatrice beatriz
    benedikt benjamin benoît berenice bernadette bernard bertille bertrand bettina bianca birgit blaise blanche
    boris bradley brenda brian brice bridget brieuc brigitte bruno bryan béatrice bénédicte bérénice caleb calvin
    camille candice capucine carl carla carlo carlos carmen carole carolina caroline catherine cathy cecilia cedric
    celia chantal charles charline charlotte cheryl chiara chloé christa christelle christian christiane christina
    christine christophe christopher cindy claire clara clarisse claudia claudine claudio clotilde clémence clément
    clémentine colette coline connor conrad constance constantin coralie corentin corinne cornelia cristina cyprien
    cyril cyrille cécile cédric céleste célestin célia céline césar dalia damian damien daniel daniela danielle
    danilo danny daphné dario darius darren dave david davide debbie deborah delphine denis denise dennis derek
    didier diego dimitri djamel dolores domenico dominik dominique donald donna doris dorothy douglas dounia dylane
    désiré edgar edith edmond edouard eduardo edwige edwin eileen eleanor elena elia eliane elias eliott elisa
    elizabeth ellen elliot eloi elsa elvira elvire emilia emilie emilio emily emma emmanuel emmanuelle emmy enzo
    eric erik erika ernest ernesto erwan esteban estelle esther estéban ethan eugène eugénie eulalie evan evelyn
    evelyne ewen fabian fabien fabienne fabio fabrice fanny farid fatima fatou faustine federica federico felipe
    ferdinand fernando fiona firmin flavie flavien florence florent florentin florian floriane francesca francesco
    francis francisco franck franz françois françoise frieda friedrich fritz frédéric félicie félicien félix gabin
    gabriel gabriela gabriella gabrielle gaspard gaston gauthier gautier gaétan gaël gaëlle geneviève geoffrey
    george georges georgia gerald geraldine germain germaine gertrude ghislain ghislaine gianni gilbert gilles gina
    gino giorgio giovanni gisèle giulia giuseppe gladys gloria gonzalo gordon graham greg gregor gregory greta
    grégory guido guilhem guillaume gustave gustavo gwen gwenaël gwenaëlle gwendoline géraldine gérard günter habib
    hakim hamza hanna hannah hans harold hassan hedwig heidi heinrich helena helga helmut henri henrietta henriette
    henry herbert hermann hervé hilda hippolyte honoré horace hortense howard hubert hugues hélène ibrahim igor ilan
    ilona ilse ilyes imane ines inga ingrid inès irina irène isaac isabel isabella isabelle isaure isidore ismaël
    ivan jacob jacqueline jacques jaime jamal james jane janet janine jared jason javier jean jeanine jeanne
    jeannette jeff jeffrey jennifer jenny jeremiah jeremy jerome jessica jessie jill joachim joan joanna joaquin
    jocelyn jocelyne jodie joel joey johan johann johanna johannes john johnny jonas jonathan jorge joris josef
    josefa joseph josette joshua josiane josé joséphine joyce joël joëlle juan juana judith jules julia julian
    juliana julie julien juliette julio justin justine jérémy jérôme jésus jürgen kaitlyn kamel karen karim karine
    karl karla katharina katherine kathleen kathy katia katja katrin kayla keith kenneth kenza kerstin kevin khadija
    kilian kira klaus kristin kurt kyle laetitia lara larissa larry lars laura laure lauren laurence laurent
    lauriane laurie laurène lazare leah leila leonard leonardo leonie leslie leticia lila lilian liliane lilou lina
    linda lionel lise livia lorenzo lorraine lothar louane louis louis-marie louisa louise loïc lucas lucia luciano
    lucie lucien lucienne lucile lucille lucy ludivine ludovic luigi luis luisa lukas lydia lydie léa léon léonard
    léonce léonie léopold madeleine mael magali magdalena mahaut mahmoud malik malika malo mamadou manfred manon
    manuel manuela marc marcel marcello marco marcus margaret margarete margaux margot marguerite maria mariam
    mariana marianna marianne mariano marie marielle marietta marilyn marina mario marion marius marjorie marlene
    marlène marta marthe martina martine marvin maryam maryse mateo mathias mathieu mathilde mathis mathéo matilda
    matteo matthew matthias matthieu maud maude maura maurice mauricio mauro maxime maximilien maël maëlle maëlys
    maëva maïa maïté megan mehdi melchior melinda melissa mercedes meryem michael michel micheline michelle michèle
    mickael mickaël miguel milena mireille miriam mirko mitchell mohamed mohammed monica monique moritz mourad
    moussa moïse muriel mustapha mylène myriam mélanie mélissa mélodie nabil nacer nadia nadine nadège naomi
    narcisse nassim natacha natalia natasha nathalie nathan nathanaël nawel neil nelly nestor nicholas nicola
    nicolas nicole nicolás nikita nikolaï nils ninon noah nolan nolwenn norbert norma noémi noémie noël noëlle
    odette odile olaf olga oliver olivia olivier omar ophélie oriane orlando ornella oskar oswald ousmane owen pablo
    pamela paola paolo pascal pascale pascaline patrice patricia patrick paul paula paulette pauline pedro peggy
    perrine petra philip philippa philippe philippine philomène pierre-yves pietro priscilla quentin rachel rachid
    rafael rafaël ralf ralph ramon ramón raoul raphaël raphaëlle raquel rayan raymond raymonde rebecca rebekka
    reinhard renata renato renaud rené renée ricardo richard rita robert roberta roberto rodolphe rodrigo roger
    roland rolf romain romane romuald roméo ronald ronan rosa rosalie rosario roxane ruben rudolf rudy russell ruth
    ryan régine régis rémi rémy rüdiger sabine sabrina sacha salim salma salomé salvador salvatore samantha samia
    samir samira samuel samy sandra sandrine sarah saskia selma serge sergio shannon sharon sheila sidonie siegfried
    sigrid silke silvia silvio simon simona simone simón sixtine slimane soazig sofia soizic solange solène sonia
    sophia sophie soraya stanislas stefan stefania stefano steffen stephan stephanie stephen steve steven stuart
    stéphane stéphanie susan suzanna suzanne sven svetlana sybille sylvain sylvaine sylvestre sylviane sylvie
    sébastien séraphine séverine tamara tanguy tania tanja tatiana teresa theresa thibaud thibault thibaut thierry
    thomas théo théodore théophile thérèse tiago tiffany timothy timothée tiphaine tobias todd tomas tommy tomás
    tristan tristane ulrich ulrike ursula valentin valentina valeria valérian valérie vanessa verena veronica
    veronika vicente vicky victoire victoria victorien victorine viktor vincent vincenzo violaine violette virgile
    virginie vivian viviane vivien vladimir volker véronique walter wanda wendy werner wilfried wilhelm william
    willy wolfgang xavier xaviera yacine yael yanis yann yannick yannis yasmina yasmine yaël yoann yohan yolande
    youssef yvan yves yvette yvon yvonne zacharie zachary zakaria zineb zinedine zita zoé zélie élie élisabeth élise
    élodie éloïse éléonore émeline émile étienne
    """.split()
)
_NAME_PAIR_RE = re.compile(
    r"\b([A-ZÀ-Ý][a-zà-ÿ]+(?:-[A-ZÀ-Ý][a-zà-ÿ]+)?)(?=([ \t]+(?:[A-ZÀ-Ý][a-zà-ÿ'’\-]{2,30}|[A-ZÀ-Ý]{3,30}))\b)"
)
_NOT_A_SURNAME = frozenset(
    """
    street road avenue lane drive boulevard and or the for with from this that these those when then else
    error warning info debug none true false class type list dict set string value values name names
    """.split()
)

_COL_GIVEN_OR_FAMILY = re.compile(
    r"(?i)^(?:.*_)?(?:first_?name|given_?name|last_?name|family_?name|sur_?name|full_?name|pr[ée]nom|nom_?de_?famille"
    r"|nom_?complet|customer_?name|client_?name|contact_?name|patient_?name|employee_?name|owner_?name)$"
)
_COL_GENERIC_NAME = re.compile(r"(?i)^(?:name|nom|contact|client|customer)$")
_COL_ADDRESS = re.compile(r"(?i)^(?:.*_)?(?:address(?:_?line_?\d)?|adresse|street|rue|addr)$")
_COL_BIRTH = re.compile(r"(?i)^(?:.*_)?(?:birth_?(?:date|day)?|date_?of_?birth|dob|date_?(?:de_?)?naissance|naissance|born)$")
_COL_PERSON_HINT = re.compile(
    r"(?i)(?:e_?mail|courriel|phone|t[ée]l|mobile|birth|naissance|dob|address|adresse|iban|ssn|nir|passport)"
)
_HARVEST_SKIP_DIRS = {".git", ".spider", ".venv", "venv", "node_modules", "__pycache__", ".tox", "dist", "build"}


def is_local_url(url: str) -> bool:
    """Return True only when the URL points to loopback/local hostnames."""
    if not url or not url.strip():
        return False
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host in {"localhost", "localhost.localdomain", "0.0.0.0"}:
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_unspecified
    except ValueError:
        return False


def _luhn_valid(digits: str) -> bool:
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def compile_safe_template(prefix: str, digits_min: int, digits_max: int) -> re.Pattern[str]:
    """Compile a bounded `<prefix><digits>` matcher without accepting arbitrary user/LLM regexes."""
    clean_prefix = (prefix or "").strip()
    if not (1 <= len(clean_prefix) <= 16) or any(ch.isspace() for ch in clean_prefix):
        raise ValueError(f"Invalid PII template prefix: {prefix!r}")
    dmin = int(digits_min)
    dmax = int(digits_max)
    if dmin < 3 or dmax < dmin or dmax > 20:
        raise ValueError(f"Invalid digit bounds for PII template: {digits_min}-{digits_max}")
    return re.compile(
        rf"(?<![A-Za-z0-9_]){re.escape(clean_prefix)}\d{{{dmin},{dmax}}}(?![A-Za-z0-9_])"
    )


class PIIRedactor:
    """Reversible session-scoped SQLite PII vault with one-way secret scrubbing for remote API payloads."""

    def __init__(
        self,
        custom_terms: Iterable[str] = (),
        allowlist: Iterable[str] = (),
        extra_secret_env_vars: Iterable[str] = (),
        session_id: str | None = None,
        ephemeral_db_path: Path | str | None = None,
        disabled_categories: Iterable[str] = (),
        skip_categories: Iterable[str] = (),
        redact_tabular_columns: bool = False,
        extra_personal_columns: dict[str, str] | None = None,
        safe_templates: Iterable[dict[str, Any]] = (),
    ) -> None:
        self.custom_terms = sorted(
            {t.strip() for t in custom_terms if t and t.strip()},
            key=len,
            reverse=True,
        )
        self.allowlist = {a.strip() for a in allowlist if a and a.strip()}
        self.allowlist_lower = {a.lower() for a in self.allowlist}
        self.extra_secret_env_vars = tuple(extra_secret_env_vars)
        merged_disabled = {
            str(c).strip().upper()
            for c in (*disabled_categories, *skip_categories)
            if str(c).strip()
        }
        self.disabled_categories = merged_disabled
        self.skip_categories = merged_disabled
        self.redact_tabular_columns = bool(redact_tabular_columns)
        self._terms: dict[str, list[tuple[str, str]]] = {}
        self.learnt_terms: int = 0
        self._extra_personal_columns: dict[str, str] = {}
        for col, cat in (extra_personal_columns or {}).items():
            self.add_personal_column(str(col), str(cat))
        self._safe_templates: list[tuple[str, str, re.Pattern[str]]] = []
        for tpl in safe_templates:
            if isinstance(tpl, dict):
                try:
                    self.add_safe_template(
                        str(tpl.get("category") or "ID"),
                        str(tpl.get("prefix") or ""),
                        int(tpl.get("digits_min") or 4),
                        int(tpl.get("digits_max") or 10),
                    )
                except (TypeError, ValueError):
                    continue

        self.session_id = session_id or str(uuid.uuid4())
        self.ephemeral_db_path: Path | None = (
            Path(ephemeral_db_path).resolve() if ephemeral_db_path is not None else None
        )
        if self.ephemeral_db_path is not None:
            self.ephemeral_db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn: sqlite3.Connection | None = sqlite3.connect(str(self.ephemeral_db_path))
            try:
                os.chmod(self.ephemeral_db_path, 0o600)
            except OSError:
                pass
        else:
            self._conn = sqlite3.connect(":memory:")

        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pii_mappings (
                session_id TEXT NOT NULL,
                category TEXT NOT NULL,
                original_value TEXT NOT NULL,
                placeholder TEXT NOT NULL UNIQUE,
                hits INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                PRIMARY KEY (session_id, category, original_value)
            )
            """
        )
        self._conn.commit()
        self._counters: dict[str, int] = {}
        self.category_counts: dict[str, int] = {}
        self.total_redactions: int = 0

    def __enter__(self) -> PIIRedactor:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _is_allowed(self, value: str) -> bool:
        stripped = value.strip()
        return stripped in self.allowlist or stripped.lower() in self.allowlist_lower

    def _token_for(self, category: str, value: str) -> str:
        if self._conn is None:
            raise RuntimeError("PIIRedactor ephemeral session database is closed.")
        row = self._conn.execute(
            "SELECT placeholder FROM pii_mappings WHERE session_id = ? AND category = ? AND original_value = ?",
            (self.session_id, category, value),
        ).fetchone()
        if row is not None:
            self._conn.execute(
                "UPDATE pii_mappings SET hits = hits + 1 WHERE session_id = ? AND placeholder = ?",
                (self.session_id, row[0]),
            )
            self._conn.commit()
            return str(row[0])

        idx = self._counters.get(category, 0) + 1
        self._counters[category] = idx
        token = f"<PII_{category}_{idx}>"
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._conn.execute(
            """
            INSERT INTO pii_mappings (session_id, category, original_value, placeholder, hits, created_at)
            VALUES (?, ?, ?, ?, 1, ?)
            """,
            (self.session_id, category, value, token, now),
        )
        self._conn.commit()
        return token

    def purge_session(self) -> int:
        """Erase all ephemeral PII mappings for this session."""
        if self._conn is None:
            return 0
        cur = self._conn.execute(
            "DELETE FROM pii_mappings WHERE session_id = ?", (self.session_id,)
        )
        self._conn.commit()
        return int(cur.rowcount or 0)

    def close(self) -> None:
        """Purge session mappings, close the SQLite handle, and delete any temp DB file."""
        if self._conn is not None:
            try:
                self.purge_session()
            finally:
                self._conn.close()
                self._conn = None
        if self.ephemeral_db_path is not None and self.ephemeral_db_path.exists():
            try:
                self.ephemeral_db_path.unlink()
            except OSError:
                pass

    def _replace_match(
        self,
        category: str,
        value: str,
        counter: list[int],
    ) -> str:
        if category in self.disabled_categories:
            return value
        if not value or _PLACEHOLDER_RE.fullmatch(value) or self._is_allowed(value):
            return value
        token = self._token_for(category, value)
        counter[0] += 1
        self.total_redactions += 1
        self.category_counts[category] = self.category_counts.get(category, 0) + 1
        return token

    def add_terms(self, category: str, values: Iterable[str]) -> int:
        """Register literal values learnt from project data under `category`."""
        added = 0
        for raw in values:
            value = str(raw).strip()
            first = re.match(r"[^\W_]+", value, flags=re.UNICODE)
            if len(value) < 4 or first is None or self._is_allowed(value):
                continue
            bucket = self._terms.setdefault(first.group(0).lower(), [])
            if any(known == value for known, _ in bucket):
                continue
            bucket.append((value, category))
            bucket.sort(key=lambda item: -len(item[0]))
            added += 1
        self.learnt_terms += added
        return added

    def add_personal_column(self, col_name: str, category: str) -> bool:
        norm = re.sub(r"[^a-z0-9_]+", "_", (col_name or "").strip().lower()).strip("_")
        cat = (category or "").strip().upper() or "CUSTOM"
        if not norm or not re.fullmatch(r"[a-z0-9_]{2,48}", norm):
            return False
        if self._extra_personal_columns.get(norm) == cat:
            return False
        self._extra_personal_columns[norm] = cat
        return True

    def add_safe_template(self, category: str, prefix: str, digits_min: int, digits_max: int) -> bool:
        cat = (category or "ID").strip().upper()
        rx = compile_safe_template(prefix, digits_min, digits_max)
        key = (cat, rx.pattern)
        if any((c, r.pattern) == key for c, _, r in self._safe_templates):
            return False
        self._safe_templates.append((cat, rx.pattern, rx))
        return True

    def add_allowlist_terms(self, terms: Iterable[str]) -> None:
        for t in terms:
            clean = str(t).strip()
            if clean:
                self.allowlist.add(clean)
                self.allowlist_lower.add(clean.lower())

    def disable_categories(self, categories: Iterable[str]) -> None:
        for c in categories:
            norm = str(c).strip().upper()
            if norm:
                self.disabled_categories.add(norm)
                self.skip_categories.add(norm)

    def learn_from_root(self, root: Path | str, max_values: int = 5000) -> int:
        """Harvest personal columns from project SQLite/CSV files and register them in this redactor."""
        added = 0
        harvested = harvest_structured_terms(
            root,
            max_values=max_values,
            extra_personal_columns=self._extra_personal_columns,
        )
        for cat, vals in harvested.items():
            added += self.add_terms(cat, vals)
        return added

    def _redact_terms(self, work: str, counter: list[int]) -> str:
        """Replace learnt literal values cleanly on word boundaries, longest first."""
        if not self._terms:
            return work
        out: list[str] = []
        pos = 0
        for word in re.finditer(r"[^\W_]+", work, flags=re.UNICODE):
            if word.start() < pos:
                continue
            for value, category in self._terms.get(word.group(0).lower(), ()):
                end = word.start() + len(value)
                if category in self.disabled_categories or work[word.start():end] != value:
                    continue
                if end < len(work) and (work[end].isalnum() or work[end] == "_"):
                    continue
                out.append(work[pos:word.start()])
                out.append(self._replace_match(category, value, counter))
                pos = end
                break
        out.append(work[pos:])
        return "".join(out)

    _SENSITIVE_COL_TOKENS = frozenset({
        "name", "full_name", "fullname", "first_name", "last_name", "nom", "prenom",
        "address", "adresse", "street", "birth", "birthdate", "birth_date", "dob",
        "date_of_birth", "naissance", "date_naissance",
    })


    def _redact_tabular_rows(self, text: str, count_box: list[int]) -> str:
        lines = text.splitlines()
        if len(lines) < 2:
            return text
        out: list[str] = []
        active_delim: str | None = None
        sensitive_indices: set[int] = set()
        for ln in lines:
            delim = "\t" if "\t" in ln else ("|" if "|" in ln else "")
            if not delim:
                active_delim = None
                sensitive_indices = set()
                out.append(ln)
                continue
            stripped = ln.strip()
            has_outer = delim == "|" and stripped.startswith("|") and stripped.endswith("|")
            cells = stripped[1:-1].split("|") if has_outer else ln.split(delim)
            if delim == "|" and all(not c.strip() or set(c.strip()) <= {"-", ":"} for c in cells):
                out.append(ln)
                continue
            norm_headers = [
                re.sub(r"[^a-z0-9_]+", "_", c.strip().lower()).strip("_") for c in cells
            ]
            matched_cols = {
                idx
                for idx, h in enumerate(norm_headers)
                if h and (h in self._SENSITIVE_COL_TOKENS or any(h.endswith("_" + tok) or h.startswith(tok + "_") for tok in ("name", "address", "birth", "nom", "adresse")))
            }
            if matched_cols:
                active_delim = delim
                sensitive_indices = matched_cols
                out.append(ln)
                continue
            if active_delim == delim and sensitive_indices:
                new_cells: list[str] = []
                for idx, raw_cell in enumerate(cells):
                    val = raw_cell.strip()
                    if (
                        idx in sensitive_indices
                        and val
                        and not _PLACEHOLDER_RE.search(val)
                        and not self._is_allowed(val)
                    ):
                        tok = self._replace_match("COL", val, count_box)
                        new_cells.append(raw_cell.replace(val, tok, 1))
                    else:
                        new_cells.append(raw_cell)
                rebuilt = (f"|{'|'.join(new_cells)}|" if has_outer else delim.join(new_cells))
                out.append(rebuilt)
                continue
            out.append(ln)
        return "\n".join(out) + ("\n" if text.endswith("\n") else "")

    def redact_text(self, text: str) -> tuple[str, int]:
        """Scrub secrets one-way, then redact PII reversibly. Returns `(redacted, count)`."""
        if not text:
            return text, 0

        # 1. One-way secret scrubbing (never stored in _token_to_value)
        work = scrub_secrets(text, extra_env_vars=self.extra_secret_env_vars)
        count_box = [0]

        # 2. Protect UUIDs and ISO timestamps from numeric PII false positives
        protected: dict[str, str] = {}

        def _protect(m: re.Match[str]) -> str:
            key = f"\x00SPIDER_PROT_{len(protected)}\x00"
            protected[key] = m.group(0)
            return key

        work = _UUID_RE.sub(_protect, work)
        work = _ISO_TS_RE.sub(_protect, work)

        # 3. Custom literal terms (case-insensitive) & learnt structured terms
        if "CUSTOM" not in self.disabled_categories:
            for term in self.custom_terms:
                if self._is_allowed(term):
                    continue
                pat = re.compile(re.escape(term), re.IGNORECASE)
                work = pat.sub(lambda m: self._replace_match("CUSTOM", m.group(0), count_box), work)

        work = self._redact_terms(work, count_box)

        for cat, _pat, rx in self._safe_templates:
            if cat not in self.disabled_categories:
                work = rx.sub(lambda m, c=cat: self._replace_match(c, m.group(0), count_box), work)

        # 4. Emails
        if "EMAIL" not in self.disabled_categories:
            work = _EMAIL_RE.sub(lambda m: self._replace_match("EMAIL", m.group(0), count_box), work)

        # 5. IBANs
        if "IBAN" not in self.disabled_categories:
            work = _IBAN_RE.sub(lambda m: self._replace_match("IBAN", m.group(0), count_box), work)

        # 6. Luhn-valid credit cards (13-19 digits + issuer prefix)
        if "CARD" not in self.disabled_categories:
            def _card_sub(m: re.Match[str]) -> str:
                raw = m.group(0).strip()
                digits = re.sub(r"\D", "", raw)
                if not _luhn_valid(digits) or not _CARD_PREFIX_RE.match(digits):
                    return m.group(0)
                return self._replace_match("CARD", raw, count_box)

            work = _CARD_RE.sub(_card_sub, work)

        # 7. US SSN and French NIR
        if "SSN" not in self.disabled_categories:
            work = _US_SSN_RE.sub(lambda m: self._replace_match("SSN", m.group(0), count_box), work)
            work = _FR_NIR_RE.sub(lambda m: self._replace_match("SSN", m.group(0), count_box), work)

        # 8. Phone numbers (require 9..15 digits)
        if "PHONE" not in self.disabled_categories:
            def _phone_sub(m: re.Match[str]) -> str:
                raw = m.group(0)
                digits = re.sub(r"\D", "", raw)
                if not (9 <= len(digits) <= 15):
                    return raw
                return self._replace_match("PHONE", raw, count_box)

            work = _PHONE_RE.sub(_phone_sub, work)

        # 9. Non-loopback IPv4 addresses
        if "IP" not in self.disabled_categories:
            def _ip_sub(m: re.Match[str]) -> str:
                ip_str = m.group(0)
                try:
                    ip = ipaddress.ip_address(ip_str)
                except ValueError:
                    return ip_str
                if ip.is_loopback or ip.is_unspecified:
                    return ip_str
                return self._replace_match("IP", ip_str, count_box)

            work = _IPV4_RE.sub(_ip_sub, work)

        # 10. Home directory usernames (/home/<user>, /Users/<user>, C:\Users\<user>)
        if "USER" not in self.disabled_categories:
            def _home_sub(m: re.Match[str]) -> str:
                prefix, user = m.group(1), m.group(2)
                if self._is_allowed(user):
                    return m.group(0)
                return prefix + self._replace_match("USER", user, count_box)

            work = _HOME_PATH_RE.sub(_home_sub, work)

        # 10b. Free-text postal addresses, announced birth dates, and names
        if "ADDRESS" not in self.disabled_categories:
            for pattern in (_ADDRESS_FR_RE, _ADDRESS_EN_RE):
                work = pattern.sub(
                    lambda m: self._replace_match("ADDRESS", m.group(0).rstrip(" ,"), count_box)
                    + m.group(0)[len(m.group(0).rstrip(" ,")):],
                    work,
                )
        if "BIRTHDATE" not in self.disabled_categories:
            work = _BIRTH_RE.sub(
                lambda m: m.group(0)[: m.start(1) - m.start(0)] + self._replace_match("BIRTHDATE", m.group(1), count_box),
                work,
            )
        if "NAME" not in self.disabled_categories:
            work = _HONORIFIC_RE.sub(
                lambda m: m.group(0)[: m.start(1) - m.start(0)] + self._replace_match("NAME", m.group(1), count_box),
                work,
            )
            pieces: list[str] = []
            cursor = 0
            for m in _NAME_PAIR_RE.finditer(work):
                given, rest = m.group(1), m.group(2)
                first = given.lower().split("-")[0]
                if m.start() < cursor or first not in _GIVEN_NAMES or rest.strip().lower() in _NOT_A_SURNAME:
                    continue
                end = m.end(1) + len(rest)
                pieces.append(work[cursor:m.start()])
                pieces.append(self._replace_match("NAME", work[m.start():end], count_box))
                cursor = end
            pieces.append(work[cursor:])
            work = "".join(pieces)

        # 11. Optional header-driven tabular columns (names, addresses, birth dates)
        if self.redact_tabular_columns:
            work = self._redact_tabular_rows(work, count_box)

        # Restore protected UUIDs and timestamps
        for key, orig in protected.items():
            work = work.replace(key, orig)

        return work, count_box[0]

    def redact_value(self, obj: Any) -> tuple[Any, int]:
        """Recursively redact PII in strings, dicts, lists, and tuples."""
        if isinstance(obj, str):
            return self.redact_text(obj)
        if isinstance(obj, list):
            total = 0
            out = []
            for item in obj:
                red, cnt = self.redact_value(item)
                out.append(red)
                total += cnt
            return out, total
        if isinstance(obj, tuple):
            total = 0
            out_t = []
            for item in obj:
                red, cnt = self.redact_value(item)
                out_t.append(red)
                total += cnt
            return tuple(out_t), total
        if isinstance(obj, dict):
            total = 0
            out_d: dict[Any, Any] = {}
            for k, v in obj.items():
                red, cnt = self.redact_value(v)
                out_d[k] = red
                total += cnt
            return out_d, total
        return obj, 0

    def restore_text(self, text: str) -> str:
        """Restore `<PII_*_N>` placeholders back to original values locally from session vault."""
        if not text or self._conn is None:
            return text
        rows = self._conn.execute(
            "SELECT placeholder, original_value FROM pii_mappings WHERE session_id = ?",
            (self.session_id,),
        ).fetchall()
        if not rows:
            return text
        lookup = {str(r[0]): str(r[1]) for r in rows}
        return _PLACEHOLDER_RE.sub(
            lambda m: lookup.get(m.group(0), m.group(0)),
            text,
        )

    def restore_value(self, obj: Any) -> Any:
        """Recursively restore `<PII_*_N>` placeholders in dicts, lists, tuples, and strings."""
        if isinstance(obj, str):
            return self.restore_text(obj)
        if isinstance(obj, list):
            return [self.restore_value(x) for x in obj]
        if isinstance(obj, tuple):
            return tuple(self.restore_value(x) for x in obj)
        if isinstance(obj, dict):
            return {k: self.restore_value(v) for k, v in obj.items()}
        return obj

    def stats(self) -> dict[str, Any]:
        """Return session metadata and aggregate counts (never exposes original PII values)."""
        distinct = 0
        if self._conn is not None:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM pii_mappings WHERE session_id = ?",
                (self.session_id,),
            ).fetchone()
            distinct = int(row[0]) if row else 0
        return {
            "session_id": self.session_id,
            "total": self.total_redactions,
            "distinct_mappings": distinct,
            **self.category_counts,
        }


def _personal_columns(
    columns: list[str],
    extra_personal_columns: dict[str, str] | None = None,
) -> dict[str, str]:
    """Map column names that hold personal data to PII categories."""
    person_table = any(_COL_PERSON_HINT.search(col) for col in columns)
    extra_map = extra_personal_columns or {}
    found: dict[str, str] = {}
    for col in columns:
        norm = re.sub(r"[^a-z0-9_]+", "_", col.strip().lower()).strip("_")
        if norm in extra_map:
            found[col] = extra_map[norm]
        elif _COL_GIVEN_OR_FAMILY.match(col) or (person_table and _COL_GENERIC_NAME.match(col)):
            found[col] = "NAME"
        elif _COL_ADDRESS.match(col):
            found[col] = "ADDRESS"
        elif _COL_BIRTH.match(col):
            found[col] = "BIRTHDATE"
    return found


def _terms_for(category: str, value: str) -> list[str]:
    value = value.strip()
    if not 4 <= len(value) <= 160 or value.isdigit():
        return []
    terms = [value]
    if category == "NAME":
        parts = value.split()
        if len(parts) >= 2 and len(parts[-1]) >= 5 and parts[-1][:1].isupper():
            terms.append(parts[-1])
    elif category == "ADDRESS" and "," in value and len(value.split(",", 1)[0].strip()) >= 8:
        terms.append(value.split(",", 1)[0].strip())
    return terms


def harvest_structured_terms(
    root: Path | str,
    max_values: int = 5000,
    max_file_bytes: int = 50_000_000,
    extra_personal_columns: dict[str, str] | None = None,
) -> dict[str, list[str]]:
    """Read project SQLite databases and CSV/TSV files read-only and extract personal column values."""
    base = Path(root)
    if not base.exists():
        return {}
    out: dict[str, list[str]] = {}
    budget = [max(0, int(max_values))]
    seen_paths = 0

    def take(category: str, raw: Any) -> None:
        if budget[0] <= 0 or raw is None:
            return
        for term in _terms_for(category, str(raw)):
            out.setdefault(category, []).append(term)
            budget[0] -= 1

    for path in base.rglob("*"):
        seen_paths += 1
        if budget[0] <= 0 or seen_paths > 20_000:
            break
        try:
            relative_parts = path.relative_to(base).parts
            if any(part in _HARVEST_SKIP_DIRS for part in relative_parts) or not path.is_file():
                continue
            if path.stat().st_size > max_file_bytes:
                continue
            suffix = path.suffix.lower()
            if suffix in {".sqlite", ".sqlite3", ".db"}:
                with open(path, "rb") as fh:
                    if fh.read(16) != b"SQLite format 3\x00":
                        continue
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
                try:
                    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
                    for table in tables:
                        quoted = '"' + table.replace('"', '""') + '"'
                        columns = [r[1] for r in conn.execute(f"PRAGMA table_info({quoted})")]
                        for col, category in _personal_columns(columns, extra_personal_columns).items():
                            qcol = '"' + col.replace('"', '""') + '"'
                            for (value,) in conn.execute(f"SELECT DISTINCT {qcol} FROM {quoted} LIMIT ?", (budget[0],)):
                                take(category, value)
                finally:
                    conn.close()
            elif suffix in {".csv", ".tsv"}:
                with open(path, encoding="utf-8", errors="replace", newline="") as fh:
                    reader = csv.reader(fh, delimiter="\t" if suffix == ".tsv" else ",")
                    header = next(reader, [])
                    wanted = {
                        header.index(c): cat
                        for c, cat in _personal_columns(header, extra_personal_columns).items()
                    }
                    if not wanted:
                        continue
                    for row in reader:
                        if budget[0] <= 0:
                            break
                        for index, category in wanted.items():
                            if index < len(row):
                                take(category, row[index])
        except (OSError, sqlite3.Error, csv.Error, UnicodeError, ValueError):
            continue
    return {cat: list(dict.fromkeys(values)) for cat, values in out.items() if values}
