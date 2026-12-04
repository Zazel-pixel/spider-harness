"""Validate mappings before allowing them into the ledger."""

from collections.abc import Mapping
from dataclasses import fields
import re

from .errors import InputError
from .model import OrderLine, Receipt

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_STATUSES = {"pending", "accepted", "cancelled"}
_DISPOSITIONS = {"restock", "quarantine"}


def require_fields(raw, model):
    if not isinstance(raw, Mapping) or set(raw) != {field.name for field in fields(model)}:
        raise InputError(f"Incorrect fields for {model.__name__}")


def identifier(value, field):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise InputError(f"{field} must be a valid identifier")
    return value


def positive_integer(value, field):
    if type(value) is not int or value < 1:
        raise InputError(f"{field} must be a positive integer")
    return value


def order_line(raw):
    require_fields(raw, OrderLine)
    return OrderLine(
        identifier(raw["order_id"], "order_id"),
        identifier(raw["line_id"], "line_id"),
        identifier(raw["sku"], "sku"),
        positive_integer(raw["units"], "units"),
    )


def receipt(raw):
    require_fields(raw, Receipt)
    status, disposition = raw["status"], raw["disposition"]
    if not isinstance(status, str) or status not in _STATUSES:
        raise InputError("status is not recognized")
    if not isinstance(disposition, str) or disposition not in _DISPOSITIONS:
        raise InputError("disposition is not recognized")
    return Receipt(
        identifier(raw["return_id"], "return_id"),
        identifier(raw["order_id"], "order_id"),
        identifier(raw["line_id"], "line_id"),
        positive_integer(raw["revision"], "revision"),
        status,
        positive_integer(raw["units"], "units"),
        identifier(raw["warehouse"], "warehouse"),
        disposition,
    )
