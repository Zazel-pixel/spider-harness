"""Editorial batch entry point and detached export projection."""

from .errors import CatalogError
from .model import Entry
from .workflow.audit import row_for
from .workflow.drafts import submit
from .workflow.feed import public_rows
from .workflow.release import publish, review, withdraw


_ACTIONS = {"submit": submit, "approve": review, "publish": publish, "withdraw": withdraw}


class Catalog:
    def __init__(self, seed):
        self._entries = {code: Entry(item) for code, item in seed.items()}
        self._audit = []
        self._seen = set()

    def apply(self, events):
        for event in events:
            if event.id in self._seen:
                continue
            if event.code not in self._entries:
                raise CatalogError("event names an unknown object")
            status = _ACTIONS[event.op](self._entries[event.code], event)
            self._seen.add(event.id)
            self._audit.append(row_for(event, status))

    def snapshot(self):
        return {"catalog": public_rows(self._entries), "audit": list(self._audit)}
