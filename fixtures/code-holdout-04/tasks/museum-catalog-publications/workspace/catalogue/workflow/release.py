from ..errors import CatalogError


def review(entry, event):
    if entry.draft is None:
        raise CatalogError("approval requires a draft")
    entry.approved = event.revision
    return "applied"


def publish(entry, event):
    if entry.draft is None or entry.approved != event.revision:
        raise CatalogError("publication requires approval")
    entry.public_revision = event.revision
    return "applied"


def withdraw(entry, event):
    if entry.draft is None or entry.draft.revision != event.revision:
        raise CatalogError("withdrawal requires the current revision")
    entry.public_revision = None
    return "applied"
