"""Write the public renderer's stable JSON format."""

import json


def write_export(stream, snapshot):
    json.dump(snapshot, stream, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    stream.write("\n")
