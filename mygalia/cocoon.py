"""Bounded, per-run pseudonymization for the supervisor and local workers."""

import csv
from dataclasses import dataclass
from io import StringIO
from itertools import islice
import json
import os
from pathlib import PurePath
import re
from secrets import token_hex
import stat
import unicodedata

from .records import _json


COCOON_MODES = ("auto", "false", "partial", "full")
COCOON_PROFILES = ("auto", "code", "enterprise")
MAX_CLASSIFICATION_BYTES = 6_000
MAX_CLASSIFICATION_PATHS = 80
MAX_COCOON_BYTES = 2_000_000
MAX_COCOON_ITEMS = 20_000
MAX_COCOON_DEPTH = 40
MAX_PII_VALUES = 512
MAX_PII_VALUE_BYTES = 256
MAX_TABLE_PATHS = 160
MAX_TABLE_FILES = 8
MAX_TABLE_FILE_BYTES = 32_768
MAX_TABLE_ROWS = 128
MAX_TABLE_COLUMNS = 64

_MODE_ALIASES = {
    "automatic": "auto", "off": "false", "none": "false", "no": "false",
    "on": "partial", "masked": "partial",
}
_DOMAINS = {
    "email": ("email", "e-mail", "courriel", "messagerie", "relance client", "newsletter", "inbox"),
    "spreadsheet": ("excel", "tableur", "classeur", "feuille de calcul", "spreadsheet", "workbook",
                    "worksheet", "pivot table", "tableau croise", "xlsx", "csv", "tsv"),
    "finance": ("facture", "factures", "invoice", "invoices", "devis", "iban", "virement",
                "tresorerie", "comptabilite", "bon de commande", "purchase order", "payables"),
    "hr_crm": ("paie", "bulletin de paie", "salarie", "candidat", "conges", "prospect", "crm", "payroll",
                "rgpd", "gdpr", "donnees personnelles", "personal data", "employee records"),
    "legal_contract": ("contrat", "contrats", "contract", "contracts", "avenant", "juridique", "nda",
                       "cgv", "terms of service", "mise en demeure", "legal notice"),
    "meeting_report": ("ordre du jour", "compte rendu", "compte-rendu", "proces-verbal", "comex",
                       "codir", "meeting minutes", "meeting agenda"),
    "document": ("docx", "odt", "pdf", "courrier", "document bureautique", "mail merge"),
}
_OFFICE_SUFFIXES = {
    "email": frozenset({".eml", ".msg"}),
    "spreadsheet": frozenset({".xlsx", ".xls", ".xlsm", ".ods", ".csv", ".tsv"}),
    "document": frozenset({".docx", ".odt", ".rtf", ".pdf", ".pptx", ".odp"}),
}
_KEYWORDS = {
    domain: re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, sorted(words, key=len, reverse=True))) + r")(?!\w)")
    for domain, words in _DOMAINS.items()
}

# Values only. Labels remain visible so the model can reason about the data shape.
_NAME = r"[^\W\d_]+(?:['’\-][^\W\d_]+)*"
_CAPITALIZED_NAME = rf"[A-ZÀ-ÖØ-Þ](?:{_NAME})?"
_TABLE_NAME = re.compile(rf"{_NAME}(?: +{_NAME}){{0,4}}")
_JSON_STRING = re.compile(r'"(?:[^"\\\x00-\x1f]|\\.)*"')
_JSON_OBJECT = re.compile(r'\{(?:[^{}"\\]|' + _JSON_STRING.pattern + r')*\}')
_JSON_COLON = re.compile(r"\s*:")
_JSON_ESCAPE = re.compile(r'\\(?:u[dD][89aAbB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}'
                          r'|u[0-9a-fA-F]{4}|["\\/bfnrt])')
_LABEL_START = r"^[ \t]*(?:[1-9][0-9]{0,6}: [ \t]*)?"
_FIRST_NAME_HEADERS = frozenset({"prenom", "first name", "firstname", "given name", "given names"})
_PERSON_HEADERS = _FIRST_NAME_HEADERS | {
    "nom de famille", "nom complet", "nom de la personne", "last name", "lastname", "surname", "family name",
    "full name", "fullname", "person name", "employee name", "claimant full name", "nom assure", "prenom assure",
    "nom de l'assure", "prenom de l'assure", "nom du salarie", "prenom du salarie",
}
EMAIL_PATTERN = re.compile(r"(?<![\w.%+\-])[\w.%+\-]{1,64}@[\w\-]{1,63}(?:\.[\w\-]{1,63}){0,6}\.[^\W\d_]{2,24}\b")
_SIGNALS = {
    "email": EMAIL_PATTERN,
    "bank_account": re.compile(r"(?<!\w)[A-Z]{2}\d{2}(?:[ \-]?[A-Z0-9]{4}){2,7}(?:[ \-]?[A-Z0-9]{1,3})?(?!\w)"),
    "social_id": re.compile(r"(?<!\w)(?:\d{3}-\d{2}-\d{4}|[12][ \t]?\d{2}[ \t]?\d{2}[ \t]?\d{2}[ \t]?"
                            r"\d{3}[ \t]?\d{3}(?:[ \t]?\d{2})?)(?!\w)"),
    "payment_card": re.compile(r"(?<!\w)(?:\d[ \-]?){12,18}\d(?!\w)"),
    "phone": re.compile(r"(?<![\w+])(?:\+\d{1,3}[ .\-]?(?:\(\d{1,4}\)[ .\-]?)?\d(?:[ .\-]?\d){7,13}|"
                        r"0[1-9](?:[ .\-]?\d{2}){4}|(?:\(\d{3}\)[ .\-]?|\d{3}[ .\-])\d{3}[ .\-]\d{4})(?!\w)"),
    "titled_name": re.compile(rf"(?<!\w)(?:Mme|M\.|Monsieur|Madame|Mrs\.|Ms\.|Mr\.|Dr\.)[ \t]+"
                              rf"(?P<value>{_CAPITALIZED_NAME}(?:[ \t]+{_CAPITALIZED_NAME}){{0,2}})\b"),
    "labelled_name": re.compile(rf"{_LABEL_START}(?:destinataire|recipient|contact|titulaire|client|customer|"
                                rf"full name|name|nom complet|nom)[ \t]*:[ \t]*(?P<value>{_NAME}"
                                rf"(?:[ \t]+{_NAME}){{1,4}})(?=[ \t]*(?:[,;|\r]|$))", re.IGNORECASE | re.MULTILINE),
    "postal_address": re.compile(rf"{_LABEL_START}(?:adresse(?: postale)?|(?:mailing |postal )?address)[ \t]*:[ \t]*"
                                  r"(?P<value>\d[^\r\n\"\\]{3,110}?)(?=[ \t]*\r?$)", re.IGNORECASE | re.MULTILINE),
}


class CocoonLimitError(ValueError):
    """The input cannot be safely transformed within Cocoon's local bounds."""


def _fold(text):
    return "".join(char for char in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(char))


def _read_table(workspace, path):
    parts = workspace.path(path).relative_to(workspace.root).parts
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(workspace.root, directory_flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(parts[-1], file_flags, dir_fd=directory), "rb") as handle:
            status = os.fstat(handle.fileno())
            if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1 or status.st_size > MAX_TABLE_FILE_BYTES:
                return ""
            raw = handle.read(MAX_TABLE_FILE_BYTES + 1)
        return raw.decode("utf-8-sig") if len(raw) <= MAX_TABLE_FILE_BYTES else ""
    finally:
        os.close(directory)


def _person_columns(header):
    names = [re.sub(r"[\s_-]+", " ", _fold(field).replace("’", "'")).strip() for field in header]
    if not 0 < len(names) <= MAX_TABLE_COLUMNS or "" in names or len(set(names)) != len(names):
        return []
    accepted = _PERSON_HEADERS | {"nom", "name"} if _FIRST_NAME_HEADERS.intersection(names) else _PERSON_HEADERS
    return [index for index, name in enumerate(names) if name in accepted]


def _table_names(raw, suffix):
    # One physical header line, followed by at most MAX_TABLE_ROWS physical lines.
    # Detect a CSV delimiter only from a header that identifies person columns.
    lines = list(islice(StringIO(raw, newline=""), MAX_TABLE_ROWS + 1))
    if not lines:
        return None
    header_line = lines[0].rstrip("\r\n")
    formats = []
    for delimiter in ("\t",) if suffix == ".tsv" else (",", ";"):
        try:
            header = next(csv.reader([header_line], delimiter=delimiter, strict=True), [])
        except csv.Error:
            continue
        columns = _person_columns(header)
        if columns:
            formats.append((delimiter, header, columns))
    multi_column = [item for item in formats if len(item[1]) > 1]
    if len(multi_column) > 1 or not formats:
        return None
    delimiter, header, columns = (multi_column or formats)[0]
    values = {}
    rows = csv.reader(lines[1:], delimiter=delimiter, strict=True)
    try:
        for row in rows:
            if len(row) != len(header):
                continue
            for index in columns:
                value = row[index].strip()
                if _TABLE_NAME.fullmatch(unicodedata.normalize("NFC", value)):
                    values[value] = None
    except csv.Error:
        # A quoted record may extend beyond the physical-line budget.
        pass
    return header_line, header, values


def _json_table_names(raw):
    records = _json(raw)
    if not isinstance(records, list):
        return (), ()
    rows = records[:MAX_TABLE_ROWS]
    if any(not isinstance(row, dict) for row in rows):
        return (), ()
    columns = {key for row in rows for key in row}
    if len(columns) > MAX_TABLE_COLUMNS:
        return (), ()
    schemas, names = set(), {}
    for row in rows:
        keys = list(row)
        person_columns = _person_columns(keys)
        if not person_columns:
            continue
        schemas.add(frozenset(keys))
        for index in person_columns:
            value = row[keys[index]]
            if isinstance(value, str):
                value = value.strip()
                if _TABLE_NAME.fullmatch(unicodedata.normalize("NFC", value)):
                    names[value] = None
    # Keep both the decoded and escaped spellings so restoring text is byte-for-byte reversible.
    spellings = dict(names)
    for value in names:
        spellings[json.dumps(value, ensure_ascii=True)[1:-1]] = None
    for token in _JSON_STRING.finditer(raw):
        if "\\" in token[0] and json.loads(token[0]).strip() in names:
            spellings[token[0][1:-1]] = None
    return schemas, spellings


def normalize_cocoon_mode(value):
    """Return a canonical mode, rejecting unknown values before an execution."""
    if value is None:
        return "auto"
    mode = _fold(value.strip()) if isinstance(value, str) else ""
    mode = _MODE_ALIASES.get(mode, mode)
    if mode not in COCOON_MODES:
        raise ValueError(f"Invalid Cocoon mode {value!r}. Expected auto, off, partial or full.")
    return mode


@dataclass(frozen=True, slots=True)
class CocoonPolicy:
    mode: str
    effective_mode: str
    mask_frontier: bool
    mask_worker: bool
    domain: str
    matched_signals: tuple[str, ...]
    profile: str = "auto"

    @property
    def is_enterprise(self):
        return self.domain != "code"

    def report(self):
        return {"mode": self.mode, "effective_mode": self.effective_mode, "mask_frontier": self.mask_frontier,
                "mask_worker": self.mask_worker, "domain": self.domain, "is_enterprise": self.is_enterprise,
                "matched_signals": list(self.matched_signals), "profile": self.profile}


def _classify_task(task, files):
    sample = task[:MAX_CLASSIFICATION_BYTES].encode()[:MAX_CLASSIFICATION_BYTES].decode(errors="ignore")
    folded = _fold(sample)
    suffixes = {PurePath(path).suffix.casefold() for path in islice(files, MAX_CLASSIFICATION_PATHS)}
    signals = {
        domain: [f"term:{match}" for match in dict.fromkeys(pattern.findall(folded))]
        for domain, pattern in _KEYWORDS.items()
    }
    scores = {domain: 2 * len(matches) for domain, matches in signals.items()}
    for domain, extensions in _OFFICE_SUFFIXES.items():
        matches = suffixes & extensions
        signals[domain].extend(f"file:{extension}" for extension in sorted(matches))
        scores[domain] += 3 * len(matches)
    domain = max(scores, key=scores.get)
    if not scores[domain]:
        indicators = [f"pattern:{label}" for label, pattern in _SIGNALS.items() if pattern.search(sample)]
        domain = "personal_data" if indicators else "code"
        signals[domain] = indicators
    return domain, signals[domain]


def resolve_cocoon(mode, task, files=(), *, profile="auto"):
    """Choose a mode from the profile, task and a bounded prefix of the manifest."""
    mode = normalize_cocoon_mode(mode)
    if profile not in COCOON_PROFILES:
        raise ValueError(f"Invalid Cocoon profile {profile!r}. Expected auto, code, or enterprise.")
    domain, signals = ("code", []) if profile == "code" else _classify_task(task, files)
    if profile == "enterprise" and domain == "code":
        domain = "enterprise"
    if profile != "auto":
        signals.insert(0, f"profile:{profile}")
    # In auto mode the cloud model never sees personal data or secrets, code included; the local
    # model keeps the real values.
    effective = "partial" if mode == "auto" else mode
    return CocoonPolicy(mode, effective, effective in {"partial", "full"}, effective == "full",
                        domain, tuple(signals[:8]), profile)


def _text_fields(value, depth=0):
    if depth > MAX_COCOON_DEPTH:
        raise CocoonLimitError("Cocoon value exceeds the nesting limit")
    yield value
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _text_fields(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _text_fields(item, depth + 1)


def _bounded_strings(value):
    size = 0
    strings = []
    for index, field in enumerate(_text_fields(value), 1):
        if index > MAX_COCOON_ITEMS:
            raise CocoonLimitError("Cocoon value exceeds the item limit")
        if isinstance(field, str):
            if len(field) > MAX_COCOON_BYTES - size:
                raise CocoonLimitError("Cocoon value exceeds the text limit")
            size += len(field.encode())
            if size > MAX_COCOON_BYTES:
                raise CocoonLimitError("Cocoon value exceeds the text limit")
            strings.append(field)
    return strings


def _signal_spans(text, patterns, start, end):
    for pattern in patterns:
        for match in pattern.finditer(text, start, end):
            yield match.span("value" if "value" in pattern.groupindex else 0)


def _escaped_json_strings(text):
    if "\\" not in text or '"' not in text:
        return
    for token in _JSON_STRING.finditer(text):
        if "\\" not in token[0]:
            continue
        try:
            decoded = json.loads(token[0])
        except ValueError:
            continue
        yield token, decoded


def _json_spellings(token, spans):
    """Map decoded signal boundaries back to their exact source spelling."""
    merged = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            left, right = merged[-1]
            merged[-1] = (left, max(right, end))
        else:
            merged.append((start, end))
    boundaries = iter(sorted({position for span in merged for position in span}))
    position = next(boundaries, None)
    if position is None:
        return []
    offsets = {}
    raw, decoded = 1, 0  # The opening quote has no place in the decoded string.
    for escape in _JSON_ESCAPE.finditer(token, 1, len(token) - 1):
        next_decoded = decoded + escape.start() - raw
        while position is not None and position <= next_decoded:
            offsets[position] = raw + position - decoded
            position = next(boundaries, None)
        raw, decoded = escape.end(), next_decoded + 1
        if position is None:
            break
    while position is not None:
        offsets[position] = raw + position - decoded
        position = next(boundaries, None)
    return [(offsets[start], offsets[end]) for start, end in merged]


def _recognized_values(text, patterns, escaped_spans):
    """Find raw signals outside JSON escapes and decoded signals inside valid strings."""
    offset = 0
    for token, decoded in _escaped_json_strings(text):
        for start, end in _signal_spans(text, patterns, offset, token.start()):
            yield text[start:end], True
        for start, end in _json_spellings(token[0], _signal_spans(decoded, patterns, 0, len(decoded))):
            start, end = token.start() + start, token.start() + end
            escaped_spans.append((start, end))
            original = text[start:end]
            yield original, "\\" not in original
        offset = token.end()
    for start, end in _signal_spans(text, patterns, offset, len(text)):
        yield text[start:end], True


def _map_strings(value, transform, key_transform=None):
    if isinstance(value, str):
        return transform(value)
    if isinstance(value, list):
        return [_map_strings(item, transform, key_transform) for item in value]
    if isinstance(value, tuple):
        return tuple(_map_strings(item, transform, key_transform) for item in value)
    if isinstance(value, dict):
        def transformed_key(key):
            if not isinstance(key, str):
                return key
            return key_transform(key, value) if key_transform is not None else transform(key)

        result = {transformed_key(key): _map_strings(item, transform, key_transform)
                  for key, item in value.items()}
        if len(result) != len(value):
            raise CocoonLimitError("Cocoon fields collide after transformation")
        return result
    return value


class CocoonRedactor:
    """Mask recognizable PII, retaining an in-memory map only for this execution."""

    def __init__(self):
        self._prefix = f"__COCOON_{token_hex(8)}_"
        self._placeholder = re.compile(re.escape(self._prefix) + r"[1-9]\d{0,3}__")
        self._next_placeholder = 1
        self._by_value = {}
        self._by_placeholder = {}
        self._literal_values = set()
        self._known_values = None
        self._table_values = set()
        self._table_headers = {}
        self._table_schemas = set()
        self._json_schemas = set()

    @property
    def redacted_count(self):
        return len(self._by_value)

    def learn_values(self, values):
        """Mask values identified by an explicit operator mapping as well as detected PII."""
        self._remember(value for value in values if isinstance(value, str) and value.strip())

    def learn_workspace_tables(self, workspace, paths):
        """Learn names from a bounded manifest prefix and return the number of new aliases."""
        before = self.redacted_count
        candidates = {path: PurePath(path).suffix.casefold() for path in islice(paths, MAX_TABLE_PATHS)
                      if isinstance(path, str) and 0 < len(path) <= 400}
        # Preserve the existing CSV/TSV selection when generic JSON also occupies the manifest prefix.
        tabular = sorted((path for path, suffix in candidates.items() if suffix in {".csv", ".tsv", ".json"}),
                         key=lambda path: candidates[path] == ".json")
        for path in tabular[:MAX_TABLE_FILES]:
            suffix = candidates[path]
            try:
                raw = _read_table(workspace, path)
                if suffix == ".json" and raw:
                    schemas, names = _json_table_names(raw)
                    self._remember(names)
                    self._table_values.update(names)
                    self._table_schemas.update(schemas)
                    self._json_schemas.update(schemas)
                    continue
                found = _table_names(raw, suffix)
            except CocoonLimitError:
                raise
            except (OSError, ValueError):
                found = None
            if found is not None:
                line, header, names = found
                self._remember(names)
                self._table_values.update(names)
                self._table_headers.setdefault(line, set()).add(path)
                self._table_schemas.add(frozenset(header))
        return self.redacted_count - before

    def _remember(self, originals, *, literal_values=None):
        additions = {}
        literal = set() if literal_values is None else literal_values
        for original in originals:
            if literal_values is None:
                literal.add(original)
            if original in self._by_value or original in additions:
                continue
            if len(original) > MAX_PII_VALUE_BYTES or len(original.encode()) > MAX_PII_VALUE_BYTES:
                raise CocoonLimitError("Cocoon detected an oversized value")
            additions[original] = None
            if len(additions) + self.redacted_count > MAX_PII_VALUES:
                raise CocoonLimitError("Cocoon distinct-value limit exceeded")
        if additions:
            # A literal alias in a raw packet must survive restoration, even if it matches our namespace.
            literals = self._by_value.keys() | additions.keys()
            for value in additions:
                while True:
                    token = f"{self._prefix}{self._next_placeholder}__"
                    self._next_placeholder += 1
                    if token not in literals:
                        break
                self._by_value[value] = token
                self._by_placeholder[token] = value
        if additions or not literal <= self._literal_values:
            self._literal_values.update(literal)
            alternatives = "|".join(map(re.escape, sorted(self._literal_values, key=lambda val: (-len(val), val))))
            self._known_values = (re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)|{self._placeholder.pattern}")
                                  if alternatives else self._placeholder)

    def _mask_string(self, text, *, schema=False):
        escapes = (match.span() for token, _ in _escaped_json_strings(text)
                   for match in _JSON_ESCAPE.finditer(text, token.start() + 1, token.end() - 1))
        escape = next(escapes, None)

        def substitute(match):
            nonlocal escape
            # A learned short name such as "n" must not replace part of the JSON escape "\\n".
            for position in match.span():
                while escape is not None and escape[1] <= position:
                    escape = next(escapes, None)
                if escape is not None and escape[0] < position < escape[1]:
                    return match[0]
            if schema and match[0] in self._table_values:
                return match[0]
            return self._by_value.get(match[0], match[0])

        return self._known_values.sub(substitute, text)

    def _mask_table_headers(self, text):
        if not self._table_headers or ("\n" not in text and "\r" not in text):
            return self._mask_string(text)
        result = []
        previous = ""
        for index, line in enumerate(StringIO(text, newline="")):
            content = line.rstrip("\r\n").removeprefix("\ufeff")
            header = content.removeprefix("1: ")
            paths = self._table_headers.get(header)
            at_table_start = index == 0 and content == header and any(separator in header for separator in ",;\t")
            numbered = content != header and previous.startswith("Lines 1-")
            schema = paths is not None and (at_table_start or numbered or previous.rstrip(":") in paths)
            result.append(self._mask_string(line, schema=schema))
            previous = content
        return "".join(result)

    def _mask_table_key(self, key, record):
        schema = (frozenset(record) in self._json_schemas
                  or any(len(columns) >= 2 and key in columns and columns <= record.keys()
                         for columns in self._table_schemas))
        return self._mask_string(key, schema=schema)

    def _mask_table_text(self, text):
        if not self._json_schemas:
            return self._mask_table_headers(text)
        pieces, offset = [], 0
        for match in _JSON_OBJECT.finditer(text):
            if match.end() - match.start() > MAX_TABLE_FILE_BYTES:
                continue
            row_text = match[0]
            try:
                row = _json(row_text)
            except ValueError:
                continue
            if frozenset(row) not in self._json_schemas:
                continue
            for token in _JSON_STRING.finditer(row_text):
                if _JSON_COLON.match(row_text, token.end()):
                    pieces.append(self._mask_table_headers(text[offset:match.start() + token.start()]))
                    pieces.append(self._mask_string(token[0], schema=True))
                    offset = match.start() + token.end()
        pieces.append(self._mask_table_headers(text[offset:]))
        return "".join(pieces)

    def mask(self, value):
        """Mask recognized values and exact repeated mentions in raw JSON-compatible data."""
        patterns = (*_SIGNALS.values(), self._placeholder)
        texts = dict.fromkeys(_bounded_strings(value))
        escaped, literal = {}, set()

        def originals():
            for text in texts:
                spans = []
                for original, is_literal in _recognized_values(text, patterns, spans):
                    if is_literal:
                        literal.add(original)
                    yield original
                if spans:
                    escaped[text] = spans

        def replace_escaped(text):
            if text not in escaped:
                return text
            pieces, offset = [], 0
            for start, end in escaped[text]:
                pieces.extend((text[offset:start], self._by_value[text[start:end]]))
                offset = end
            return "".join((*pieces, text[offset:]))

        self._remember(originals(), literal_values=literal)
        if self._known_values is None:
            return value
        masked = _map_strings(value, lambda text: self._mask_table_text(replace_escaped(text)),
                              lambda key, row: self._mask_table_key(replace_escaped(key), row))
        _bounded_strings(masked)
        return masked

    def restore(self, value):
        """Restore only placeholders issued by this instance in a single pass."""
        _bounded_strings(value)
        restored = _map_strings(value, lambda text: self._placeholder.sub(
            lambda match: self._by_placeholder.get(match[0], match[0]), text,
        ))
        _bounded_strings(restored)
        return restored

    def mask_text(self, text):
        return self.mask(text)

    def restore_text(self, text):
        return self.restore(text)
