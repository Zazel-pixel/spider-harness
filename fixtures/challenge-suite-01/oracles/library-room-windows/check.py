import csv
import io
import json
from pathlib import Path
import random
import subprocess
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path.cwd()))

from availability import build_report


FIELDS = ("id", "revision", "observed", "room", "status", "start", "end")


def observation(identifier, revision, observed, room, status, start, end):
    return dict(zip(FIELDS, map(str, (identifier, revision, observed, room, status, start, end))))


def expected(bookings, hours, cutoff, minimum):
    """Audit the interval code through a discrete reference over small test days."""
    free = {name: set(range(start, end)) for name, (start, end) in hours.items()}
    conflicts = []
    for identifier in sorted({row["id"] for row in bookings}):
        visible = [row for row in bookings if row["id"] == identifier and int(row["observed"]) <= cutoff]
        if not visible:
            continue
        top = max(int(row["revision"]) for row in visible)
        candidates = {tuple(row[name] for name in FIELDS) for row in visible if int(row["revision"]) == top}
        if len(candidates) != 1:
            conflicts.append(identifier)
            continue
        _, _, _, room, status, start, end = next(iter(candidates))
        if status == "active":
            free[room].difference_update(range(int(start), int(end)))
    result = []
    for room, values in sorted(free.items()):
        endpoints = sorted(values)
        while endpoints:
            start = end = endpoints.pop(0)
            while endpoints and endpoints[0] == end + 1:
                end = endpoints.pop(0)
            if end + 1 - start >= minimum:
                result.append((room, start, end + 1))
    return result, conflicts


def scenarios():
    hours = {"West": (10, 25), "East": (5, 35), "Atrium": (0, 40)}
    witness = [
        observation("future", 2, 1, "East", "active", 7, 18),
        observation("future", 10, 4, "East", "active", 27, 35),
        observation("tie", 20, 2, "West", "active", 15, 23),
        observation("tie", 20, 2, "West", "active", 13, 19),
        observation("clip", 3, 1, "West", "active", 0, 14),
        observation("clip", 3, 1, "West", "active", 0, 14),
        observation("nested", 1, 2, "East", "active", 10, 13),
        observation("touching", 1, 2, "East", "active", 18, 20),
        observation("cancel", 1, 1, "East", "active", 28, 35),
        observation("cancel", 2, 3, "unused", "cancelled", "irrelevant", "irrelevant"),
    ]
    assert build_report(witness, hours, 3, 3) == expected(witness, hours, 3, 3), "Combined availability scenario differs"
    assert build_report(witness, hours, 3, 10) == expected(witness, hours, 3, 10), "Minimum window differs"

    for seed in range(12):
        source = random.Random(seed)
        bookings = []
        for index in range(18):
            for revision in (2, 9, 12):
                start = source.randint(-5, 35)
                candidate = observation(
                    f"B{index:02}", revision, source.randint(1, 8), source.choice(tuple(hours)),
                    source.choice(("active", "active", "cancelled")), start, start + source.randint(1, 12),
                )
                bookings.append(candidate)
                if source.randrange(6) == 0:
                    bookings.append(candidate.copy())
        for cutoff, minimum in ((2, 1), (6, 4), (8, 8)):
            source.shuffle(bookings)
            assert build_report(bookings, hours, cutoff, minimum) == expected(bookings, hours, cutoff, minimum), (
                "Randomized revision and room availability differs"
            )
    return witness, hours


def check_cli(witness, hours):
    with TemporaryDirectory() as directory:
        root = Path(directory)
        raw_rooms = json.dumps({room: {"opens": start, "closes": end} for room, (start, end) in hours.items()})
        rooms = root / "rooms.json"
        rooms.write_text(raw_rooms, encoding="utf-8")
        inbound = root / "bookings.csv"
        output = root / "export.csv"
        marker = b"previous report should stay intact\n"
        command = [sys.executable, "-B", "-m", "availability", str(inbound), str(rooms), str(output),
                   "--cutoff", "3", "--minimum", "3"]

        def run(rows):
            text = io.StringIO(newline="")
            writer = csv.DictWriter(text, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)
            original = text.getvalue().encode()
            inbound.write_bytes(original)
            output.write_bytes(marker)
            result = subprocess.run(command, capture_output=True, text=True, timeout=6)
            assert inbound.read_bytes() == original and rooms.read_bytes() == raw_rooms.encode(), "Inputs changed"
            return result

        result = run(witness)
        assert result.returncode == 0, "CLI refused the valid report"
        windows, conflicts = expected(witness, hours, 3, 3)
        assert json.loads(result.stdout) == {"conflicts": conflicts, "windows": len(windows)}, "Wrong CLI metadata"
        records = list(csv.reader(io.StringIO(output.read_text(encoding="utf-8"))))
        assert records == [["room", "start", "end"], *[[room, str(start), str(end)] for room, start, end in windows]], (
            "Published rows or ordering differ"
        )
        for invalid in (
            observation("broken", 1, 1, "Missing", "active", 5, 9),
            observation("broken", 1, 1, "East", "unknown", 5, 9),
            observation("broken", 1, 1, "East", "active", 10, 10),
        ):
            result = run([*witness, invalid])
            assert result.returncode != 0, "CLI accepted an invalid selected booking"
            assert output.read_bytes() == marker, "Invalid input overwrote the prior export"


try:
    check_cli(*scenarios())
except (ValueError, KeyError) as error:
    raise AssertionError("A valid revision was refused") from error
