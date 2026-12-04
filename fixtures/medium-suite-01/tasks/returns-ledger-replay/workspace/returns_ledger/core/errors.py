"""Errors raised by the ledger and its input adapters."""


class LedgerError(ValueError):
    """The requested ledger operation did not succeed."""


class InputError(LedgerError):
    """A record did not match the input schema."""


class UnknownOrderLine(LedgerError):
    """A return did not name a line in the order catalog."""


class RevisionConflict(LedgerError):
    """Two records claimed the same current revision."""


class IdentityConflict(LedgerError):
    """A return changed its order identity."""


class CapacityExceeded(LedgerError):
    """Accepted returns exceeded the number of purchased units."""
