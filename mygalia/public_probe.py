"""Read-only evidence selectors from an explicitly configured public probe."""

from dataclasses import dataclass
import json
from pathlib import PurePosixPath
import re

from .workspace import Workspace, redact, test_path


_LIMIT = 4000
_CATEGORY = re.compile(r"[a-z][a-z0-9_]{0,39}")
_CATEGORY_WORD = re.compile(r"\b[a-z][a-z0-9_]{0,39}\b")


def match_public_diagnostic(diagnostics, assertion):
    matches = set(diagnostics).intersection(_CATEGORY_WORD.findall(assertion))
    return next(iter(matches)) if len(matches) == 1 else None


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate probe field")
        result[key] = value
    return result


def _read_selector(workspace, item):
    if not isinstance(item, dict) or set(item) != {"path", "start"}:
        raise ValueError("Invalid probe selector")
    path, start = item["path"], item["start"]
    if (not isinstance(path, str) or not path or not path.isprintable() or "\\" in path
            or path.startswith(("@", "~")) or type(start) is not int or start < 1):
        raise ValueError("Invalid probe selector")
    relative = PurePosixPath(path)
    if (relative.is_absolute() or relative.as_posix() != path or test_path(path)
            or redact(path, workspace.root) != path):
        raise ValueError("Invalid probe path")
    workspace.path(path)
    return path, start


@dataclass(frozen=True)
class PublicProbeResult:
    control: str
    variant: str
    items: tuple[dict, ...]
    diagnostic: str | None = None


@dataclass(frozen=True)
class PublicProbe:
    argv: tuple[str, ...]
    diagnostics: tuple[str, ...] = ()
    edit_before_pi: bool = True
    pi_source_windows: bool = True
    followup: bool = False
    companion_diagnostics: tuple[str, ...] = ()
    pi_revision_receipt: bool = False

    @classmethod
    def from_json(cls, raw: str):
        value = json.loads(raw, object_pairs_hook=_unique_object)
        edit_before_pi = True
        pi_source_windows = True
        followup = False
        companions = []
        pi_revision_receipt = False
        if isinstance(value, dict):
            required = {"argv", "diagnostics"}
            optional = {"edit_before_pi", "pi_source_windows", "followup", "companion_diagnostics",
                        "pi_revision_receipt"}
            if not required <= value.keys() <= required | optional:
                raise ValueError("Public probe requires argv and diagnostics with recognized optional settings")
            argv, diagnostics = value["argv"], value["diagnostics"]
            if (not isinstance(diagnostics, list) or not 1 <= len(diagnostics) <= 16
                    or not all(isinstance(label, str) and _CATEGORY.fullmatch(label) for label in diagnostics)
                    or len(set(diagnostics)) != len(diagnostics)):
                raise ValueError("Public probe diagnostics must be one to sixteen distinct lowercase labels")
            edit_before_pi = value.get("edit_before_pi", True)
            if type(edit_before_pi) is not bool:
                raise ValueError("Public probe edit_before_pi must be a boolean")
            pi_source_windows = value.get("pi_source_windows", True)
            if type(pi_source_windows) is not bool:
                raise ValueError("Public probe pi_source_windows must be a boolean")
            followup = value.get("followup", False)
            if type(followup) is not bool:
                raise ValueError("Public probe followup must be a boolean")
            pi_revision_receipt = value.get("pi_revision_receipt", False)
            if type(pi_revision_receipt) is not bool:
                raise ValueError("Public probe pi_revision_receipt must be a boolean")
            companions = value.get("companion_diagnostics", [])
            if (not isinstance(companions, list) or len(companions) > 2
                    or not all(isinstance(label, str) and label in diagnostics for label in companions)
                    or len(set(companions)) != len(companions)):
                raise ValueError("Public probe companion_diagnostics must select up to two distinct declared labels")
        else:
            argv, diagnostics = value, []
        if (not isinstance(argv, list) or not argv
                or not all(isinstance(arg, str) and arg and "\0" not in arg for arg in argv)):
            raise ValueError("Public probe requires a JSON argv array or an object with argv and diagnostics")
        return cls(tuple(argv), tuple(diagnostics), edit_before_pi=edit_before_pi,
                   pi_source_windows=pi_source_windows, followup=followup, companion_diagnostics=tuple(companions),
                   pi_revision_receipt=pi_revision_receipt)

    def run(self, sandbox, root, *, assertion="") -> PublicProbeResult | None:
        argv = list(self.argv)
        if not argv or not all(isinstance(arg, str) and arg and "\0" not in arg for arg in argv):
            return None
        diagnostic = None
        if self.diagnostics:
            diagnostic = match_public_diagnostic(self.diagnostics, assertion)
            if diagnostic is None:
                return None
            argv.append(diagnostic)
        try:
            result = sandbox.run(root, argv, write=False, timeout=6, limit=_LIMIT)
            if result.code or result.timed_out or len(result.output.encode()) > _LIMIT:
                return None
            response = json.loads(result.output, object_pairs_hook=_unique_object)
            if not isinstance(response, dict) or set(response) != {"control", "variant", "reads"}:
                return None
            control, variant, reads = response["control"], response["variant"], response["reads"]
            if (not all(isinstance(code, str) and _CATEGORY.fullmatch(code) for code in (control, variant))
                    or control == variant or not isinstance(reads, list) or not 1 <= len(reads) <= 4):
                return None
            workspace = Workspace(root)
            selectors = tuple(_read_selector(workspace, item) for item in reads)
            if len(set(selectors)) != len(selectors):
                return None
        except (OSError, RuntimeError, ValueError):
            return None
        return PublicProbeResult(control, variant, tuple(
            {"kind": "read", "path": path, "start": start} for path, start in selectors
        ), diagnostic)
