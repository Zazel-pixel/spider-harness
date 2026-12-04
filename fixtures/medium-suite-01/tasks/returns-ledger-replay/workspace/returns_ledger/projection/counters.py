"""Maintain sparse integer totals."""


def add(counts, key, delta):
    updated = counts.get(key, 0) + delta
    if updated:
        counts[key] = updated
    else:
        counts.pop(key, None)
    return updated
