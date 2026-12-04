"""Validate workbook program output and commit it only through the independent check."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from .formulas import FormulaError
from .records import _nonfinite, _unique
from .records_plan import _Image, _read
from .workbook_program import WORKBOOK_PROGRAM_FILE_LIMITS
from .workspace import Workspace, test_path
from .xlsx import _ARCHIVE_BYTES, _BATCH_CELLS, _ROW_GROUPS, _coordinates, _fingerprint, _literal_value, apply_rows


_REPLY_BYTES = 64 * 1024
_HINTS = {
    "proposal_json": "Return a JSON object with unique keys and finite numbers.",
    "proposal_size": "Keep the complete workbook result within 64 KiB.",
    "proposal_shape": "Return only groups with sheet, an A1 start and non-empty rows of cells.",
    "proposal_limit": "Return at most 16 groups and 96 cells.",
    "proposal_scope": "Keep every edit inside a declared workbook target range.",
    "proposal_incomplete": "The declared calculation must populate every target cell.",
    "proposal_overlap": "Write each target cell at most once.",
    "proposal_cell": "Each cell must be a scalar literal, null, or an object containing only formula as text.",
    "invalid_scope": "The prepared workbook output scope is invalid.",
    "workspace_changed": "The workbook or one of its input files changed during the operation.",
    "workbook_update": "Use supported XLSX literals and formulas on the permitted workbook cells.",
    "workbook_formula": "Use A1 formula references, arithmetic, SUM, SUMIFS with equality criteria, and IF.",
    "commit_failed": "The workbook proposal could not be installed.",
    "oracle_rejected": "The independent check rejected the workbook proposal.",
    "oracle_failed": "The independent check did not return a usable result.",
}


class WorkbookProgramRejected(ValueError):
    def __init__(self, reason, *, oracle_code=None):
        self.reason = reason
        self.hint = _HINTS[reason]
        self.oracle_code = oracle_code
        super().__init__(self.hint)


class WorkbookProgramRollbackFailed(RuntimeError):
    """The active workbook could not be safely restored to its initial revision."""


@dataclass(frozen=True)
class WorkbookProgramApplied:
    groups: int
    cells: int


@dataclass(frozen=True)
class _Revision:
    image: _Image
    identity: tuple[int, ...]


def _validated_groups(reply, targets):
    if not isinstance(reply, str):
        raise WorkbookProgramRejected("proposal_json")
    if len(reply) > _REPLY_BYTES:
        raise WorkbookProgramRejected("proposal_size")
    try:
        raw_size = len(reply.encode())
    except UnicodeError:
        raise WorkbookProgramRejected("proposal_json") from None
    if raw_size > _REPLY_BYTES:
        raise WorkbookProgramRejected("proposal_size")
    try:
        value = json.loads(reply, object_pairs_hook=_unique, parse_constant=_nonfinite)
    except (ValueError, RecursionError):
        raise WorkbookProgramRejected("proposal_json") from None
    if not isinstance(value, dict) or set(value) != {"groups"}:
        raise WorkbookProgramRejected("proposal_shape")
    groups = value["groups"]
    if not isinstance(groups, list) or not groups:
        raise WorkbookProgramRejected("proposal_shape")
    if len(groups) > _ROW_GROUPS:
        raise WorkbookProgramRejected("proposal_limit")

    cells = set()
    for group in groups:
        if not isinstance(group, dict) or set(group) != {"sheet", "start", "rows"}:
            raise WorkbookProgramRejected("proposal_shape")
        sheet, rows = group["sheet"], group["rows"]
        if not isinstance(sheet, str) or not isinstance(rows, list) or not rows:
            raise WorkbookProgramRejected("proposal_shape")
        ranges = targets.get(sheet)
        if not ranges:
            raise WorkbookProgramRejected("proposal_scope")
        try:
            first_row, first_column = _coordinates(group["start"])
        except ValueError:
            raise WorkbookProgramRejected("proposal_shape") from None
        for row_number, row in enumerate(rows, first_row):
            if not isinstance(row, list) or not row:
                raise WorkbookProgramRejected("proposal_shape")
            if len(cells) + len(row) > _BATCH_CELLS:
                raise WorkbookProgramRejected("proposal_limit")
            for column, value in enumerate(row, first_column):
                if not any(top <= row_number <= bottom and left <= column <= right
                           for top, left, bottom, right in ranges):
                    raise WorkbookProgramRejected("proposal_scope")
                cell = sheet, row_number, column
                if cell in cells:
                    raise WorkbookProgramRejected("proposal_overlap")
                cells.add(cell)
                if isinstance(value, dict):
                    if value.keys() != {"formula"} or not isinstance(value["formula"], str):
                        raise WorkbookProgramRejected("proposal_cell")
                else:
                    try:
                        _literal_value(value)
                    except ValueError:
                        raise WorkbookProgramRejected("proposal_cell") from None
    return groups, len(cells)


def _revision(workspace, path, limit):
    try:
        before = _fingerprint(workspace.path(path).stat(follow_symlinks=False))
        image = _read(workspace, path, limit)
        after = _fingerprint(workspace.path(path).stat(follow_symlinks=False))
    except (OSError, ValueError):
        raise WorkbookProgramRejected("workspace_changed") from None
    if before != after:
        raise WorkbookProgramRejected("workspace_changed")
    return _Revision(image, after)


def _render(workspace, workbook, initial, groups):
    try:
        with TemporaryDirectory(prefix="gamma-workbook-candidate-") as temporary:
            staged = Workspace(Path(temporary), test_edits=workspace.test_edits)
            path = staged.path(workbook)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(initial.data)
            path.chmod(initial.mode)
            apply_rows(staged, workbook, groups)
            return _read(staged, workbook, _ARCHIVE_BYTES)
    except FormulaError:
        raise WorkbookProgramRejected("workbook_formula") from None
    except (OSError, ValueError, RuntimeError):
        raise WorkbookProgramRejected("workbook_update") from None


def _install(workspace, workbook, output, expected, *, before_commit=None):
    temporary = None
    try:
        target = workspace.path(workbook)
        with NamedTemporaryFile(prefix=".gamma-workbook-program-", dir=target.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(output.data)
            handle.flush()
            os.fchmod(handle.fileno(), output.mode)
            os.fsync(handle.fileno())
            candidate_identity = _fingerprint(os.fstat(handle.fileno()))
        if before_commit is not None:
            before_commit()
        if _revision(workspace, workbook, _ARCHIVE_BYTES) != expected:
            raise WorkbookProgramRejected("workspace_changed")
        temporary.replace(target)
        temporary = None
    except WorkbookProgramRejected:
        raise
    except (OSError, ValueError):
        raise WorkbookProgramRejected("commit_failed") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return candidate_identity[:2]


def _restore(workspace, workbook, initial, installed):
    try:
        current = _revision(workspace, workbook, _ARCHIVE_BYTES)
        if current.image == initial.image:
            return
        if current != installed:
            raise WorkbookProgramRejected("workspace_changed")
        _install(workspace, workbook, initial.image, current)
        if _revision(workspace, workbook, _ARCHIVE_BYTES).image != initial.image:
            raise WorkbookProgramRejected("workspace_changed")
    except (OSError, ValueError):
        raise WorkbookProgramRollbackFailed("The workbook program output could not be safely restored.") from None


def apply_workbook_program(workspace, prepared, reply, verify, *, require_all_targets=False):
    """Apply bounded workbook edits, then run ``verify()`` on the live workspace."""
    workbook = prepared.workbook
    if (not isinstance(workbook, str) or prepared.outputs != (workbook,) or workbook not in prepared.fingerprints
            or Path(workbook).suffix.lower() != ".xlsx" or (not workspace.test_edits and test_path(workbook))):
        raise WorkbookProgramRejected("invalid_scope")
    groups, cells = _validated_groups(reply, prepared.targets)
    if require_all_targets and cells != sum((bottom - top + 1) * (right - left + 1)
                                            for ranges in prepared.targets.values()
                                            for top, left, bottom, right in ranges):
        raise WorkbookProgramRejected("proposal_incomplete")
    sources = {path: WORKBOOK_PROGRAM_FILE_LIMITS.get(Path(path).suffix.lower())
               for path in prepared.fingerprints if path != workbook}
    if any(limit is None for limit in sources.values()):
        raise WorkbookProgramRejected("invalid_scope")

    expected = _revision(workspace, workbook, _ARCHIVE_BYTES)
    if expected.image.fingerprint != prepared.fingerprints[workbook]:
        raise WorkbookProgramRejected("workspace_changed")
    initial_sources = {path: _revision(workspace, path, limit) for path, limit in sources.items()}
    if any(state.image.fingerprint != prepared.fingerprints[path] for path, state in initial_sources.items()):
        raise WorkbookProgramRejected("workspace_changed")

    def check_sources():
        if any(_revision(workspace, path, limit) != initial_sources[path] for path, limit in sources.items()):
            raise WorkbookProgramRejected("workspace_changed")

    proposal = _render(workspace, workbook, expected.image, groups)
    identity = _install(workspace, workbook, proposal, expected, before_commit=check_sources)
    installed = None
    try:
        current = _revision(workspace, workbook, _ARCHIVE_BYTES)
        if current.image != proposal or current.identity[:2] != identity:
            raise WorkbookProgramRejected("workspace_changed")
        installed = current
        try:
            outcome = verify()
        except Exception:
            raise WorkbookProgramRejected("oracle_failed") from None
        code = outcome.get("code") if isinstance(outcome, dict) else None
        if type(code) is not int or not 0 <= code <= 255:
            raise WorkbookProgramRejected("oracle_failed")
        if code:
            raise WorkbookProgramRejected("oracle_rejected", oracle_code=code)
        check_sources()
        if _revision(workspace, workbook, _ARCHIVE_BYTES) != installed:
            raise WorkbookProgramRejected("workspace_changed")
    except BaseException:
        _restore(workspace, workbook, expected, installed)
        raise
    return WorkbookProgramApplied(len(groups), cells)
