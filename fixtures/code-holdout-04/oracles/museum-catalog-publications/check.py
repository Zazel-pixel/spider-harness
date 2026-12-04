"""Independent checks of the public catalogue command and editorial API."""

import json
from pathlib import Path
import random
from subprocess import run
import sys
from tempfile import TemporaryDirectory


ROOT = Path.cwd().resolve()
sys.path.insert(0, str(ROOT))

from catalogue import Catalog, CatalogError
from catalogue.io import load_seed, parse_event


FIRST = "DR-099"
SECOND = "CE-012"
SEED = [{"code": FIRST, "collection": "drawing"}, {"code": SECOND, "collection": "ceramic"}]


def put_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


def seed_from(path, rows=SEED):
    put_json(path, rows)
    return load_seed(path)


def event(identifier, operation, code, revision, **fields):
    return {"id": identifier, "op": operation, "code": code, "revision": revision, **fields}


def draft(identifier, code, revision, title, *, year=1892, tags=()):
    return event(identifier, "submit", code, revision, metadata={"title": title, "year": year, "tags": list(tags)})


def apply(book, *events):
    book.apply(map(parse_event, events))


def error_if_accepted(label, func):
    try:
        func()
    except CatalogError:
        return
    raise AssertionError(f"{label}: expected a catalogue error")


def publications_are_frozen(seed):
    book = Catalog(seed)
    apply(book, draft("a", FIRST, 4, "Ink flowers", tags=("ink",)),
          event("b", "approve", FIRST, 4), event("c", "publish", FIRST, 4))
    published = book.snapshot()["catalog"]
    assert len(published) == 1, "A valid publication disappeared"
    apply(book, draft("d", FIRST, 5, "Ink and blooms", tags=("flower",)))
    assert book.snapshot()["catalog"] == published, "A later draft changed the frozen public revision"
    error_if_accepted("draft was published before approval", lambda: apply(book, event("e", "publish", FIRST, 5)))
    error_if_accepted("old approval", lambda: apply(book, event("e", "approve", FIRST, 4)))
    apply(book, event("e", "approve", FIRST, 5))
    assert book.snapshot()["catalog"] == published, "Approval made the draft public"
    error_if_accepted("withdraw draft instead of public revision", lambda: apply(book, event("f", "withdraw", FIRST, 5)))
    apply(book, event("f", "withdraw", FIRST, 4))
    assert book.snapshot()["catalog"] == [], "Withdrawal left a public record"
    apply(book, event("g", "publish", FIRST, 5))
    assert book.snapshot()["catalog"][0]["revision"] == 5, "Withdrawal invalidated a later approval"
    assert book.snapshot()["catalog"][0]["title"] == "Ink and blooms", "Wrong revision became public"


def replay_identity_and_revisions(seed):
    book = Catalog(seed)
    first = draft("SAME", SECOND, 2, "  E\u0301tude\t de\nport ", tags=(" Dock ", "paper", "dock"))
    equivalent = draft("SAME", SECOND, 2, "Étude de port", tags=("paper", "dock"))
    same_revision = {**equivalent, "id": "same"}
    apply(book, first, equivalent, same_revision, draft("stale", SECOND, 1, "Earlier text"),
          event("review", "approve", SECOND, 2), event("release", "publish", SECOND, 2))
    report = book.snapshot()
    assert [row["id"] for row in report["audit"]] == ["SAME", "same", "stale", "review", "release"], "Replay lost or duplicated an audit record"
    assert [row["status"] for row in report["audit"]] == ["applied", "unchanged", "stale", "applied", "applied"], "Revision outcomes differ"
    assert report["catalog"][0]["title"] == "Étude de port" and report["catalog"][0]["tags"] == ["dock", "paper"], "Metadata normalization differs"
    error_if_accepted("conflicting reuse of an event ID", lambda: apply(book, {**equivalent, "revision": 3}))
    error_if_accepted("same revision with different content", lambda: apply(book, draft("different", SECOND, 2, "Different title")))
    assert book.snapshot() == report, "Rejected replays changed state"


def atomic_batches_and_detached_exports(seed):
    book = Catalog(seed)
    apply(book, draft("draft", FIRST, 1, "Stencil"), event("approve", "approve", FIRST, 1),
          event("print", "publish", FIRST, 1))
    previous = book.snapshot()
    new_draft = draft("draft-next", FIRST, 2, "Revised stencil")
    error_if_accepted("draft change preceding invalid approval", lambda: apply(
        book, new_draft, event("unrelated", "approve", SECOND, 1),
    ))
    assert book.snapshot() == previous, "Failed draft batch changed the public report"
    apply(book, event("still-approved", "publish", FIRST, 1))
    previous = book.snapshot()
    valid = event("trial", "withdraw", FIRST, 1)
    bad = event("follow-up", "publish", SECOND, 5)
    error_if_accepted("mixed valid and invalid API batch", lambda: apply(book, valid, bad))
    assert book.snapshot() == previous, "Failed batch changed the public API state or audit"
    apply(book, valid)
    assert book.snapshot()["catalog"] == [], "Failed batch retained its event ID"
    apply(book, new_draft, event("next-review", "approve", FIRST, 2), event("next-release", "publish", FIRST, 2))
    assert book.snapshot()["catalog"][0]["revision"] == 2, "Failed batch retained the draft's event ID"
    report = book.snapshot()
    report["audit"][0]["id"] = "temporary client label"
    report["catalog"].append({})
    assert book.snapshot()["audit"][0]["id"] == "draft", "Snapshot audit exposes mutable internal state"
    assert len(book.snapshot()["catalog"]) == 1, "Snapshot catalogue exposes mutable internal state"


def generated_histories(temp):
    rng = random.Random(31301)
    keys = [f"MC-{n:03}" for n in range(100, 113)]
    rng.shuffle(keys)
    seed = seed_from(temp / "generated-seed.json", [{"code": key, "collection": "regional"} for key in keys])
    book = Catalog(seed)
    verbs = []
    expected = {}
    for i, key in enumerate(keys):
        revision = rng.randint(2, 20)
        first = f"Collection entry {key}"
        next_title = f"Revised collection entry {key}"
        verbs.extend((draft(f"{i}/draft", key, revision, first), event(f"{i}/review", "approve", key, revision),
                      event(f"{i}/publish", "publish", key, revision), draft(f"{i}/pending", key, revision+1, next_title),
                      draft(f"{i}/stale", key, revision-1, "Older title")))
        if i % 3 == 0:
            verbs.append(event(f"{i}/withdraw", "withdraw", key, revision))
        elif i % 3 == 1:
            verbs.append(event(f"{i}/approve_next", "approve", key, revision+1))
            expected[key] = (revision, first)
        else:
            verbs.extend((event(f"{i}/approve_next", "approve", key, revision+1),
                          event(f"{i}/publish_next", "publish", key, revision+1)))
            expected[key] = (revision+1, next_title)
    for chunk in range(0, len(verbs), 7):
        apply(book, *verbs[chunk:chunk+7])
    report = book.snapshot()
    actual = [(row["code"], row["revision"], row["title"]) for row in report["catalog"]]
    assert actual == [(key, *expected[key]) for key in sorted(expected)], "Generated history changed public data or ordering"
    assert sum(row["status"] == "stale" for row in report["audit"]) == len(keys), "Generated stale entries weren't classified"
    apply(book, *reversed(verbs))
    assert book.snapshot() == report, "Idempotent replay changed an established catalogue or audit"


def command(seed, events, output):
    return run([sys.executable, "-B", "-m", "catalogue", "--seed", str(seed), "--events", str(events),
                "--output", str(output)], cwd=ROOT, capture_output=True, timeout=10)


def command_is_atomic_and_strict(temp):
    seeds, events, output = (temp / name for name in ("seed.json", "events.jsonl", "out.json"))
    put_json(seeds, SEED)
    prefix = [draft("draft", FIRST, 5, "Early Arrival"), event("approval", "approve", FIRST, 5),
              event("publish", "publish", FIRST, 5)]
    source = "\n".join(json.dumps(item) for item in prefix) + "\n"
    events.write_text(source, encoding="utf-8")
    result = command(seeds, events, output)
    assert result.returncode == 0 and output.is_file(), "The public command rejected a valid batch"
    previous = output.read_bytes()
    assert json.loads(previous)["catalog"][0]["code"] == FIRST, "The command exported the wrong object"
    assert command(seeds, events, output).returncode == 0 and output.read_bytes() == previous, "Repeated exports differ in bytes"

    rejected = (
        json.dumps(event("bad", "approve", FIRST, True)),
        json.dumps(draft("bad", FIRST, 6, "A title", year=True)),
        json.dumps(event("bad", "approve", FIRST, 5, another="unexpected")),
        json.dumps(event("bad", "approve", FIRST, 5, metadata={"title": "Unexpected"})),
        json.dumps(event("publish", "withdraw", FIRST, 5)),
        json.dumps(event("bad", "publish", SECOND, 1)),
        '{"id":"bad","op":"approve","code":"DR-099","revision":4,"revision":5}',
        '{"id":"bad","op":"approve","code":"DR-099","revision":NaN}',
    )
    for bad in rejected:
        events.write_text(source + bad + "\n", encoding="utf-8")
        process = command(seeds, events, output)
        assert process.returncode == 2 and process.stderr.startswith(b"catalog error:"), "Invalid command input was accepted or not reported"
        assert output.read_bytes() == previous, "Invalid command input changed the existing export"
    missing = temp / "not-created.json"
    assert command(seeds, events, missing).returncode == 2 and not missing.exists(), "Failed command created an output file"


def main():
    with TemporaryDirectory(prefix="museum-catalogue-check-") as temporary:
        temp = Path(temporary)
        seed = seed_from(temp / "api-seed.json")
        publications_are_frozen(seed)
        replay_identity_and_revisions(seed)
        atomic_batches_and_detached_exports(seed)
        generated_histories(temp)
        command_is_atomic_and_strict(temp)


if __name__ == "__main__":
    main()
