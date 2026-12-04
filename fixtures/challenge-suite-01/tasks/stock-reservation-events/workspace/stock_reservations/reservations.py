from dataclasses import dataclass, replace

ACTIVE = "active"
CLOSED = {"fulfill": "fulfilled", "release": "released"}


@dataclass(frozen=True)
class Reservation:
    warehouse: str
    sku: str
    quantity: int
    revision: int
    status: str = ACTIVE

    @property
    def location(self):
        return self.warehouse, self.sku

    def close(self, event):
        return replace(self, revision=event.revision, status=CLOSED[event.action])
