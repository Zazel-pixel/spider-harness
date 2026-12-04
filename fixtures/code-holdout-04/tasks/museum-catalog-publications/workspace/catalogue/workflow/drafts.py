from ..model import Draft


def submit(entry, event):
    if entry.draft and event.revision == entry.draft.revision:
        return "unchanged"
    entry.draft = Draft(event.revision, event.metadata)
    return "applied"
