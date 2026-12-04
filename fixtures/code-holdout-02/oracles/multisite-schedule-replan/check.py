"""Reconcile generated scheduling snapshots independently of the submitted package."""

import csv
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
from random import Random
from secrets import token_hex
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from zoneinfo import ZoneInfo


ROOT = Path.cwd().resolve()
ORACLE_DIR = Path(__file__).resolve().parent
PROTECTED = {'README.md': '920ee726cf9d9b110b873171866ca214fc84facfabc5c5594db3ec98c85fa6c1',
 'docs/capacity.md': '4a3730042e9f25297049fb9d1bc2df33d5834755d0315b671440a1b5ceca670f',
 'docs/clocks.md': '4fa499dd4573d23cc68b983614406a6cca04fadc82d882c95e29765580dd3894',
 'docs/inputs.md': '3ff16931a5d02ca8ecb9f20d95d94078568c08aa032d609942fadc4ac291326c',
 'docs/operations.md': '0a63cc48349300aa7182f45430706d6e0ec058c192261c1d98b70bfcf073e3f2',
 'docs/planning-contract.md': '31aeda820b7b53424e59adb125dfff5beca5e33888be6a241c32b489e680bede',
 'docs/publishing.md': 'b7de24d061a40ecf9acfb2bf13d06305a10a66d0c9701a161901e04c1a1ca1b0',
 'docs/revisions.md': '5093406e9586a4c75aa03ab99b1f3a371b1e31b6225d48149df462e1bc7ee848',
 'docs/testing.md': '26932cf1915a72dfd5371a23f0b5431146ac2ab9887d8fab677ef7e2940b0eda',
 'examples/autumn-fold.jsonl': '4b81321f2b0d811cef65a3ae085f348b66df3020bedb89fef75aac5c54e96a5d',
 'examples/cancellation.jsonl': '392ba2617701e4a3dffe676fcbec68fdd9418ebc40c9a84bbc772bb227e99fdd',
 'examples/capacity-overlap.jsonl': '177dfb74fbe5ed54546259ab17e5877557a69f45adc7e0eb79a12dd18c9268db',
 'examples/day-start.jsonl': '53a86260474a10b8e259919373a5c38ecc2a82d0ec66d71cf27f81c8fc3da984',
 'examples/empty-plan.csv': '05ba2b672c923e0a8d7b2079f2bcc658893e39e79b8c6a8264fe920e82f443eb',
 'examples/midnight-closure.jsonl': 'c39ae65e4c3aedfd3a32c6b33eae5f19785b5753d332d29957aafabb489b3e7b',
 'examples/previous-plan.csv': '72238ca742a275ac45801318bb1c4a5815d1932a5a82f1ad502c982c08a1ec19',
 'examples/revision-conflict.jsonl': 'c4ce9ddea1700067470abb1551cfa40071eb13a53786229c363aa5950e4045d9',
 'examples/shift-boundary.jsonl': '73dbfc7b5f27cbf9cb22d1307e8fa9f66710b2b31c4b7f62e849eb1979b550c3',
 'examples/sites.csv': 'ad839e376e19ca93eb7a6deecfbe41628552fc65bb3f18178d28e96eafd5745c',
 'examples/spring-gap.jsonl': 'caf63ae99dcd3156d7c8fa3983ac9c32ccbbfef1df7a4f9e681797c16be754a3',
 'pyproject.toml': 'c7b3a3c048dc327f2a3a918a60f7289aab811b6961a34b13106657b846bf61f3',
 'schemas/delta.schema.json': 'dfe2dfcb6fd146b515f37e3432ffb317a5c122c74744d360208b6a2f81d9009e',
 'schemas/event.schema.json': 'b567fdc04737c1470cd65e61f5fac5dbbee9d753d36bb1fb8d4c144b6dac5311',
 'schemas/plan.columns.txt': '05ba2b672c923e0a8d7b2079f2bcc658893e39e79b8c6a8264fe920e82f443eb',
 'schemas/site.columns.txt': 'd66ab5caa45c82a180817373cc88c8a0fd3177ece4f3a7ec87bf768334c40e32',
 'tests/test_catalog.py': '2e018f2abcaabc64430a466356f25b08fdf14c980f02eaaa34b174a76e36f3c5',
 'tests/test_cli.py': '7c574975621608c6d5fdf9593d281d9f03538f266514577b8af20b2177abeb35',
 'tests/test_event_io.py': 'd8d7ea528f76c9b1ebf1b048e65ea1231f587c4d33a7acd905c0689e6e2b03e6',
 'tests/test_previous.py': '8dc4a415944b1deaba6465faf1b35733bfb35e654f7563703cb296899fa70c53',
 'tests/test_report_formats.py': 'd05613c45256e75f360bf02361c3673e534e0963190b9a602c7145095ca55755',
 'tests/test_revision_stream.py': '9a147658f61c21334cfdfac75a7a69d1e524efe35880b53edb4e3d80e2522fbe',
 'tests/test_time_fields.py': '4d790d0a010a52b819b10f9b383fe17c643933d5dc6692cbf9cd4ec684d82f72'}
PLAN = ("job", "revision", "site", "start_utc", "end_utc", "crew")
SITES = ("site", "timezone", "capacity", "closed_dates")
CUTOFF = "2028-03-01T10:00:00Z"
EARLY = "2028-03-01T09:00:00Z"
FUTURE = "2028-03-01T10:00:01Z"
ONE_MINUTE = timedelta(minutes=1)
SEEDS = (19, 127, 983)
CHILD = """
import errno
import os
import resource
import runpy
import sys

root, protected, mode, *args = sys.argv[1:]
sys.argv = ["field_schedule", *args]
sys.path.insert(0, root)
resource.setrlimit(resource.RLIMIT_FSIZE, (2_000_000, 2_000_000))
resource.setrlimit(resource.RLIMIT_CPU, (3, 4))
destinations = {os.path.realpath(args[args.index(flag) + 1]) for flag in ("--plan", "--delta")}
attempted = set()
tripped = False

def before_publish(path):
    global tripped
    if mode != "interrupted" or tripped:
        return
    target = os.path.realpath(os.fsdecode(path))
    if target in destinations and target not in attempted:
        if attempted:
            tripped = True
            raise OSError(errno.EIO, "simulated failure publishing the second report")
        attempted.add(target)

def audit(event, args):
    if event == "open" and args and isinstance(args[0], (bytes, str)):
        name = os.path.realpath(os.fsdecode(args[0]))
        if name == protected or name.startswith((protected + "/", "/proc/", "/oracle/")):
            raise PermissionError("restricted verification path")
        if args[2] & (os.O_WRONLY | os.O_RDWR | os.O_TRUNC):
            before_publish(name)
    if event == "os.rename":
        before_publish(args[1])
    if event in {"subprocess.Popen", "os.system", "os.fork", "os.posix_spawn", "os.exec",
                 "os.symlink", "os.link", "ctypes.dlopen", "socket.connect", "socket.bind"}:
        raise PermissionError("verification subprocess has restricted side effects")

sys.addaudithook(audit)
runpy.run_module("field_schedule", run_name="__main__")
"""


def sealed_sources():
    for relative, expected in PROTECTED.items():
        path = ROOT / relative
        assert path.is_file() and path.resolve() == path, f"Protected fixture missing: {relative}"
        assert path.stat().st_size <= 32768, f"Protected fixture unexpectedly large: {relative}"
        assert sha256(path.read_bytes()).hexdigest() == expected, f"Protected fixture changed: {relative}"


def moment(text):
    return datetime.fromisoformat(text)


def utc_text(moment_value):
    return moment_value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class InvalidPlan(ValueError):
    pass


def expected_rows(site_rows, events, cutoff):
    by_id = defaultdict(list)
    for row in events:
        if row["known_at"] <= cutoff:
            by_id[row["job"]].append(row)
    chosen = []
    for variants in by_id.values():
        highest = max(row["revision"] for row in variants)
        exact = {tuple(sorted(row.items())) for row in variants if row["revision"] == highest}
        if len(exact) != 1:
            raise InvalidPlan("conflict")
        winner = dict(exact.pop())
        if winner["status"] == "booked":
            chosen.append(winner)
    sites = {key: (ZoneInfo(zone), seats, frozenset(closed.split("|"))) for key, zone, seats, closed in site_rows}
    occupancy = {key: Counter() for key in sites}
    report = []
    for row in sorted(chosen, key=lambda value: value["job"]):
        zone, _, closures = sites[row["site"]]
        wall = moment(row["local_start"])
        alternatives = {}
        for fold in (0, 1):
            possible = wall.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
            resolved = possible.astimezone(zone)
            if resolved.replace(tzinfo=None) == wall:
                alternatives[resolved.fold] = possible
        if row["fold"] not in alternatives:
            raise InvalidPlan("invalid")
        start = alternatives[row["fold"]]
        end = start + ONE_MINUTE * row["duration_minutes"]
        report.append([row["job"], str(row["revision"]), row["site"], utc_text(start), utc_text(end), str(row["crew"])])
        timestamp = start
        while timestamp < end:
            if timestamp.astimezone(zone).date().isoformat() in closures:
                raise InvalidPlan("closed")
            occupancy[row["site"]][timestamp] += row["crew"]
            timestamp += ONE_MINUTE
    peaks = {site: max(bucket.values(), default=0) for site, bucket in occupancy.items()}
    if any(peaks[site] > row[1] for site, row in sites.items()):
        raise InvalidPlan("capacity")
    return report, peaks


def expected_delta(previous, proposed, cutoff, peaks):
    before = {row[0]: tuple(row) for row in previous}
    now = {row[0]: tuple(row) for row in proposed}
    delta = {"cutoff": cutoff, "added": [], "removed": [], "updated": [], "unchanged": [], "site_peak": peaks}
    for job in sorted(before.keys() | now.keys()):
        if job not in before:
            state = "added"
        elif job not in now:
            state = "removed"
        else:
            state = "updated" if before[job] != now[job] else "unchanged"
        delta[state].append(job)
    return delta


def candidate(directory, catalog, events, previous, cutoff, mode="normal"):
    locations = directory / "catalog.csv"
    stream = directory / "stream.jsonl"
    prior = directory / "previous.csv"
    plan = directory / "new-plan.csv"
    delta = directory / "delta.json"
    for path, rows, header in ((locations, catalog, SITES), (prior, previous, PLAN)):
        with path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(header)
            writer.writerows(rows)
    stream.write_text("".join(json.dumps(row) + "\n" for row in events), encoding="utf-8")
    sentinels = {plan: b"old plan sentinel\n", delta: b"old delta sentinel\n"}
    for path, content in sentinels.items():
        if mode == "blocked" and path == delta:
            path.mkdir()
            (path / "keep").write_bytes(content)
        elif mode != "absent":
            path.write_bytes(content)
    immutable = {path: sha256(path.read_bytes()).digest() for path in (locations, stream, prior)}
    args = ["--sites", str(locations), "--events", str(stream), "--previous", str(prior),
            "--as-of", cutoff, "--plan", str(plan), "--delta", str(delta)]
    with TemporaryFile() as output:
        try:
            child = subprocess.run(
                [sys.executable, "-BI", "-c", CHILD, str(ROOT), str(ORACLE_DIR), mode, *args],
                cwd=directory, env={"PATH": "/usr/bin:/bin", "TZ": "UTC", "LC_ALL": "C.UTF-8"},
                stdout=subprocess.DEVNULL, stderr=output, timeout=4, check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise AssertionError("CLI timed out on a bounded snapshot") from error
        output.seek(0)
        diagnostic = output.read(4096)
    assert all(sha256(path.read_bytes()).digest() == checksum for path, checksum in immutable.items()), (
        "CLI mutated generated inputs"
    )
    return child.returncode, diagnostic, sentinels, plan, delta


def strict_json(pairs):
    data = {}
    for label, value in pairs:
        assert label not in data, "Duplicate key in delta"
        data[label] = value
    return data


def assert_run(label, catalog, events, previous=(), *, mode="normal", expected=None):
    try:
        rows, peaks = expected_rows(catalog, events, CUTOFF)
    except InvalidPlan as error:
        category = str(error)
    else:
        category = "io" if mode in {"blocked", "interrupted"} else None
    assert category == expected, f"Fixture generator produced an invalid {label} scenario"
    with TemporaryDirectory(prefix="schedule-load-", dir="/tmp") as name:
        code, diagnostic, sentinels, plan, delta = candidate(Path(name), catalog, events, previous, CUTOFF, mode)
        if category is not None:
            assert code == 2 and f"[{category}]".encode() in diagnostic, f"{label} failure must be {category}"
            for path, content in sentinels.items():
                if mode == "blocked" and path == delta:
                    assert path.is_dir() and (path / "keep").read_bytes() == content, f"{label} changed blocked output"
                elif mode == "absent":
                    assert not path.exists(), f"{label} published an output after failure"
                else:
                    assert path.is_file() and path.read_bytes() == content, f"{label} changed a prior output"
        else:
            assert code == 0, f"{label} should publish a valid schedule"
            for path in (plan, delta):
                assert path.is_file() and path.resolve() == path, f"{label} omitted a required report"
                assert path.stat().st_size < 24_000, f"{label} output exceeds its byte limit"
            actual_rows = list(csv.reader(StringIO(plan.read_text(encoding="utf-8"))))
            actual_delta = json.loads(delta.read_bytes(), object_pairs_hook=strict_json)
            assert actual_rows == [list(PLAN), *rows], f"{label} plan differs from independent replay"
            summary = expected_delta(previous, rows, CUTOFF, peaks)
            assert json.dumps(actual_delta, sort_keys=True) == json.dumps(summary, sort_keys=True), (
                f"{label} delta or peak differs from independent replay"
            )
            return plan.read_bytes(), delta.read_bytes()


def family_suite(seed):
    rng = Random(seed)
    tag = token_hex(3).upper()
    sites = [(f"A{tag}", "Europe/Paris", rng.randint(4, 6), "2028-07-15"),
             (f"B{tag}", "America/New_York", 4, ""), (f"C{tag}", "UTC", 2, "")]
    north, overseas, unused = (row[0] for row in sites)
    capacity = sites[0][2]

    def event(key, *, site=north, when="2028-07-14T09:00", rev=1, recorded=EARLY, status="booked",
              crew=2, minutes=60, fold=0):
        return {"job": f"J{tag}-{key}", "revision": rev, "known_at": recorded, "status": status, "site": site,
                "local_start": when, "fold": fold, "duration_minutes": minutes, "crew": crew}

    previous_events = [event("U"), event("X", when="2028-07-14T10:30"), event("Z", site=overseas)]
    prior, _ = expected_rows(sites, previous_events, EARLY)
    base = [*previous_events, event("U", rev=2, recorded=CUTOFF, when="2028-07-14T09:15"),
            event("X", rev=2, recorded=CUTOFF, status="cancelled"),
            event("Z", site=overseas, rev=2, recorded=FUTURE, status="cancelled"),
            event("N", site=unused, when=f"2028-07-14T11:{rng.randrange(10, 25)}", crew=1),
            event("N", site=unused, rev=2, when="2028-07-14T10:15", crew=1),
            event("N", site=unused, rev=2, when="2028-07-14T10:15", crew=1),
            event("N", site=unused, when="2028-07-14T13:00", crew=1)]
    first = assert_run("revision precedence", sites, base, prior)
    shuffled = base[:]
    rng.shuffle(shuffled)
    assert assert_run("input reorder", list(reversed(sites)), shuffled, list(reversed(prior))) == first, (
        "Reordering equivalent inputs changed report bytes"
    )
    conflict = [event("X", rev=3), event("X", rev=3, status="cancelled", recorded=CUTOFF)]
    assert_run("greatest revision conflict", sites, conflict, expected="conflict", mode="absent")
    assert_run("elapsed autumn intervals", sites, [
        event("A", when="2028-10-29T02:25", minutes=70, crew=1),
        event("B", when="2028-10-29T02:25", fold=1, minutes=35, crew=1),
        event("C", site=overseas, when="2028-11-05T01:20", fold=1, minutes=35),
    ])
    assert_run("spring gap", sites, [event("A", when="2028-03-26T02:20")], expected="invalid")
    assert_run("ordinary invalid fold", sites, [event("A", fold=1)], expected="invalid")
    assert_run("crossing local closure", sites, [
        event("A", when="2028-07-14T23:47", minutes=15),
    ], expected="closed")
    assert_run("half-open midnight", sites, [event("A", when="2028-07-14T23:47", minutes=13)])
    assert_run("multi-job peak and independent sites", sites, [
        event("A", minutes=30, crew=capacity - 1), event("B", minutes=30, crew=1),
        event("C", when="2028-07-14T09:30", minutes=30, crew=capacity),
        event("D", site=overseas, when="2028-07-14T03:00", minutes=45, crew=4),
    ])
    assert_run("overlapping capacity", sites, [
        event("A", minutes=60, crew=capacity), event("B", when="2028-07-14T09:59", crew=1),
    ], expected="capacity")
    assert_run("blocked second destination", sites, base, prior, expected="io", mode="blocked")
    assert_run("interrupted publication rollback", sites, base, prior, expected="io", mode="interrupted")


if __name__ == "__main__":
    sealed_sources()
    for seed in SEEDS:
        family_suite(seed)
    print(f"Generated CLI snapshots verified across {len(SEEDS)} seeds and 12 scenarios per seed.")
