import json


def write_result(stream, counts, snapshot):
    json.dump({"counts": counts, "snapshot": snapshot}, stream, ensure_ascii=False, sort_keys=True)
    stream.write("\n")
