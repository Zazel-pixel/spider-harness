def public_rows(entries):
    result = []
    for code, entry in sorted(entries.items()):
        if entry.public_revision is None:
            continue
        data = entry.draft.metadata
        result.append({"code": code, "collection": entry.seed.collection, "revision": entry.public_revision,
                       "title": data.title, "year": data.year, "tags": list(data.tags)})
    return result
