#!/usr/bin/env python3
"""Run `mygalia` while logging every request sent to the cloud model.

Usage: frontier_log.py LOG.jsonl <mygalia arguments...>
Only the supervisor process is instrumented: Tarantula runs in its own process and does not appear here.
The log is used to count what the cloud model actually received.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mygalia import models  # noqa: E402
from mygalia.cli import main  # noqa: E402

log = Path(sys.argv[1])
_original = models.http_json


def logged_http_json(url, payload=None, **kwargs):
    if payload is not None and "/api/tags" not in url:
        with log.open("a") as f:
            f.write(json.dumps({"url": url, "payload": payload}, ensure_ascii=False) + "\n")
    return _original(url, payload, **kwargs)


models.http_json = logged_http_json
sys.exit(main(sys.argv[2:]))
