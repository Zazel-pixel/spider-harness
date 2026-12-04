"""Byte-stable JSON for operators and downstream commands."""

import json


def write_report(snapshot, stream, *, compact=False):
    if compact:
        stream.write(json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
    else:
        stream.write(json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
