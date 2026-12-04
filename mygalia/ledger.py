"""Shared, append-only reservation accounting across benchmark invocations."""

from contextlib import contextmanager
from decimal import Decimal
import fcntl
import json
import os
from pathlib import Path
from uuid import uuid4


class SpendLimit(ValueError):
    pass


def amount(raw):
    value = Decimal(str(raw))
    if not value.is_finite() or value < 0:
        raise ValueError("Invalid USD amount in the budget ledger")
    return value


class SpendLedger:
    def __init__(self, path, limit):
        self.path = Path(path)
        self.limit = amount(limit)
        if self.limit <= 0:
            raise ValueError("The shared USD cap must be positive")

    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            rows = [json.loads(line) for line in handle]
            if not rows:
                self._append(handle, {"cap_usd": str(self.limit)})
            elif amount(rows[0]["cap_usd"]) != self.limit:
                raise ValueError("The shared ledger has a different USD cap")
            open_calls, charged = {}, Decimal(0)
            for entry in rows[1:]:
                key = entry["id"]
                if "reserve" in entry:
                    if key in open_calls:
                        raise ValueError("Duplicate reservation in the budget ledger")
                    open_calls[key] = amount(entry["reserve"])
                else:
                    del open_calls[key]
                    charged += amount(entry["charge"])
            yield handle, open_calls, charged

    @staticmethod
    def _append(handle, record):
        handle.seek(0, os.SEEK_END)
        handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())

    def reserve(self, price):
        price = amount(price)
        with self._locked() as (handle, open_calls, charged):
            if charged + sum(open_calls.values()) + price > self.limit:
                raise SpendLimit("The next request would exceed the shared USD cap")
            key = uuid4().hex
            self._append(handle, {"id": key, "reserve": str(price)})
            return key

    def charge(self, key, price):
        with self._locked() as (handle, open_calls, _):
            if key not in open_calls:
                raise ValueError("No matching budget reservation")
            self._append(handle, {"id": key, "charge": str(amount(price))})

    def report(self):
        with self._locked() as (_, open_calls, charged):
            reserved = sum(open_calls.values())
            return {
                "cap_usd": str(self.limit), "charged_usd": str(charged), "reserved_usd": str(reserved),
                "remaining_usd": str(max(Decimal(0), self.limit - charged - reserved)),
            }
