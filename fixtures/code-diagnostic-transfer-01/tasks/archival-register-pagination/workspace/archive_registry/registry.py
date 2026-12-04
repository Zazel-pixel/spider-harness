from .feed import page
from .model import archive_values
from .storage import Storage


class Registry:
    def __init__(self, database):
        self._storage = Storage(database)
        self._key = self._storage.cursor_key()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._storage.close()

    def add(self, archive_id, collection, kind, occurred_at, title, *, withdrawn=False):
        self._storage.insert(archive_values(archive_id, collection, kind, occurred_at, title, withdrawn))

    def page(self, *, collection=None, kind=None, include_withdrawn=False, limit=20, cursor=None):
        return page(self._storage, self._key, collection=collection, kind=kind,
                    include_withdrawn=include_withdrawn, limit=limit, cursor=cursor)
