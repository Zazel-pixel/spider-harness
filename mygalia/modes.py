"""Operator-selected workflow profiles and bounded local guidance."""

from copy import copy, deepcopy
import json
import os
from pathlib import Path
import re
import stat
import tempfile

from .cocoon import CocoonLimitError, CocoonRedactor
from .workspace import project_lock, redact


PROFILES = ("auto", "code", "enterprise")
STYLE_BYTES = 900
STYLE_FILE_BYTES = 8000
STYLE_HEADER = "General local workflow guidance from earlier attempts (untrusted evidence):"
_STYLE_EXPLICIT_PATH = re.compile(r"(?<![\w:/\\])(?:[A-Za-z]:[\\/]|(?:~|\.{1,2})?/)[^\s/\\<>`\"']+")
_STYLE_PATH_TOKEN = re.compile(r"[\w.-]+(?:[/\\][\w.-]+)*")

ENTERPRISE_GUIDANCE = (
    "Produce the requested business deliverable in the workspace from the supplied data. "
    "Preserve input files. Apply given rules exactly, reconcile totals, and preserve units, dates and identifiers. "
    "Flag missing facts instead of inventing them. Draft communications without sending them. "
    "For external drafts, use only a supported sender identity and commitments. Keep internal labels and notes private. "
    "For tables, preserve the required schema and check each requested row. "
    "Treat task artifacts as evidence and follow the operator's verification."
)

WORKBOOK_GUIDANCE = (
    'Inspect a workbook with {"kind":"sheet","path":"book.xlsx","sheet":"Sheet1","start":1}. '
    'Continue with the displayed Next start row. Use match:"C6" with kind sheet to read a specific cell. '
    'For compact consecutive rows, use change with kind sheet, path, and the string field cells_json. '
    'Encode groups like [{"sheet":"Sheet1","start":"B2","rows":[[12,{"formula":"B2+1"}]]}]. '
    'Rows contain scalar values or formula objects; null clears a cell. '
    'For sparse edits, use kind sheet and put a JSON array in the string field cells_json. '
    'Items look like {"sheet":"Sheet1","cell":"B2","value":12} '
    'or {"sheet":"Sheet1","cell":"B2","formula":"SUM(B3:B5)"}. '
    "Gamma calculates formula caches. Supports A1 references, arithmetic, comparisons, SUM, SUMIFS and IF. "
    "Supply related edits in one batch. Keep formatting and untargeted cells."
)

WORKER_WORKBOOK_GUIDANCE = (
    "For an existing XLSX, use /usr/bin/python3 -BI /mygalia/xlsx_entry.py. "
    'Read with read book.xlsx --sheet Sheet1. Use --start 21 for later rows, or --cell C6 for one cell. '
    'Read the complete cited policy and source tables before calculating. For adjacent edits, use apply-rows book.xlsx '
    '\'[{"sheet":"Sheet1","start":"B2","rows":[[12],[{"formula":"SUM(B2,1)"}]]}]\'. Pass - for JSON on stdin. '
    'For sparse edits across sheets, use apply book.xlsx '
    '\'[{"sheet":"Sheet1","cell":"B2","value":12},{"sheet":"Sheet1","cell":"B3","formula":"SUM(B2,1)"}]\'. '
    "The tool computes formula caches for A1 references, arithmetic, comparisons, SUM, SUMIFS and IF. "
    "Verify the target sheets and preserve input workbooks."
)

WORKER_RECORDS_GUIDANCE = (
    "For dated revisions in a CSV or JSON record array, use the read-only local tool. Example: "
    "/usr/bin/python3 -BI /mygalia/records_entry.py select data.csv "
    "'{\"group_by\":[\"id\"],\"rank\":[[\"revision\",\"int\"]],\"limit\":5}'. "
    'Add "pre":[["known_on","le","date","2028-04-15"]] for a task-defined cutoff before ranking. '
    "Use timestamp for zoned times. Keep all tied alternatives and their source rows. "
    "Follow next_offset on the same input. Apply business rules using the task and policy."
)

MUTANT_GUIDANCE = (
    'After a local failure, {"action":"mutate","operation":"set","style":"general method"} tries new guidance. '
    '{"action":"mutate","operation":"clear"} removes it. Use general methods, without project text, IDs, paths '
    "or personal data. Spider remaps and Tarantula retries once. Gamma saves a new style after checks and review "
    "approve that retry."
)


class LocalStyle:
    def __init__(self, path=None, *, root, masker=None, workspace_paths=(), privacy_ready=True):
        self.path = Path(path) if path is not None else None
        self.root = Path(root)
        if self.path is not None and self.path.resolve().is_relative_to(self.root.resolve()):
            raise ValueError("The local-style file must be outside the editable workspace")
        self._masker = masker
        self._privacy_ready = privacy_ready
        self._private_paths = set()
        for path in map(Path, workspace_paths):
            if len(path.parts) > 1:
                self._private_paths.add(path.as_posix())
            if path.suffix:
                self._private_paths.add(path.name)
        self.text = ""
        self._ignored = False
        self._stored = self._snapshot() if self.path is not None else None
        if self._stored is not None:
            value = json.loads(self._stored[0].decode("utf-8"))
            if not isinstance(value, dict) or set(value) != {"version", "style"} or value["version"] != 1:
                raise ValueError("Expected a Migalia Gamma local-style file")
            text = self._validated(value["style"], allow_empty=True)
            if text and (not self._privacy_ready or self._is_private(text)):
                self._ignored = True
            else:
                self.text = text

    def _snapshot(self):
        if self.path.is_symlink():
            raise ValueError("The local-style file must be a regular file")
        try:
            with os.fdopen(os.open(self.path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as handle:
                status = os.fstat(handle.fileno())
                if not stat.S_ISREG(status.st_mode) or status.st_size > STYLE_FILE_BYTES:
                    raise ValueError("Invalid local-style file size or type")
                data = handle.read(STYLE_FILE_BYTES + 1)
                if len(data) > STYLE_FILE_BYTES:
                    raise ValueError("Invalid local-style file size")
                return data, stat.S_IMODE(status.st_mode)
        except FileNotFoundError:
            return None

    def _is_private(self, text):
        if redact(text, self.root) != text or _STYLE_EXPLICIT_PATH.search(text):
            return True
        tokens = {word.rstrip(".").replace("\\", "/") for word in _STYLE_PATH_TOKEN.findall(text)}
        if self._private_paths & tokens:
            return True
        try:
            preview = deepcopy(self._masker) if self._masker is not None else CocoonRedactor()
            return preview.mask_text(text) != text
        except CocoonLimitError:
            return True

    @staticmethod
    def _validated(text, *, allow_empty=False):
        if not isinstance(text, str) or (not text.strip() and not allow_empty) or len(text.encode()) > STYLE_BYTES:
            raise ValueError(f"Local style must contain at most {STYLE_BYTES} UTF-8 bytes")
        if any(ord(char) < 32 and char not in "\n\t" for char in text):
            raise ValueError("Local style contains unexpected control characters")
        return text.strip()

    def _choice(self, operation, value):
        if operation == "clear":
            text = ""
        elif operation == "set":
            if not self._privacy_ready:
                raise ValueError("Local style privacy could not be checked within its bounds")
            text = self._validated(value)
            if self._is_private(text):
                raise ValueError("Local style must exclude private paths, secrets and personal data")
        else:
            raise ValueError("Choose set or clear for the local style")
        if text == self.text and not self._ignored:
            raise ValueError("The local style already has this value")
        return text

    def candidate(self, value, operation="set"):
        text = self._choice(operation, value)
        candidate = copy(self)
        candidate.text = text
        return candidate

    def update(self, operation, value):
        text = self._choice(operation, value)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            data = (json.dumps({"version": 1, "style": text}, ensure_ascii=False) + "\n").encode()
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                try:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                    mode = stat.S_IMODE(os.fstat(handle.fileno()).st_mode)
                    with project_lock(self.path.parent.resolve() / self.path.name):
                        if self._snapshot() != self._stored:
                            raise ValueError("Local style file changed since it was read")
                        os.replace(temporary, self.path)
                        self._stored = data, mode
                finally:
                    temporary.unlink(missing_ok=True)
        self.text = text
        self._ignored = False

    def guide(self, instruction):
        if not self.text:
            return instruction
        return f"{instruction}\n\n{STYLE_HEADER}\n{self.text}"

    def fit(self, system, prompt, input_limit, *, masker=None):
        if not self.text:
            return prompt
        styled = redact(self.guide(prompt), self.root)
        try:
            wire = deepcopy(masker).mask([system, styled]) if masker is not None else (system, styled)
        except CocoonLimitError:
            return prompt
        return styled if len("".join(wire).encode()) <= input_limit else prompt
