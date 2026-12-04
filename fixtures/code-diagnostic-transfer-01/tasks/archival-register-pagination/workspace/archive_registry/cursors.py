import base64
import binascii
from dataclasses import dataclass
import hmac
import json

from .errors import ArchiveError
from .model import valid_position


@dataclass(frozen=True)
class Boundary:
    sequence: int
    position: tuple[str, str]


def issue(key, sequence, position, filters):
    payload = json.dumps([1, sequence, position, filters], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(hmac.digest(key, payload, "sha256") + payload).decode("ascii")


def consume(key, token, filters):
    if not isinstance(token, str) or not 1 <= len(token) <= 512:
        raise ArchiveError("invalid cursor")
    try:
        wire = base64.b64decode(token, altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(wire).decode("ascii") != token:
            raise ValueError
        signature, payload = wire[:32], wire[32:]
        if not hmac.compare_digest(signature, hmac.digest(key, payload, "sha256")):
            raise ValueError
        version, sequence, position, stored_filters = json.loads(payload)
        if (type(version) is not int or version != 1
                or type(sequence) is not int or sequence < 1
                or not isinstance(position, list) or len(position) != 2 or not valid_position(*position)
                or stored_filters != list(filters)):
            raise ValueError
    except (ValueError, TypeError, binascii.Error):
        raise ArchiveError("invalid cursor") from None
    return Boundary(sequence, tuple(position))
