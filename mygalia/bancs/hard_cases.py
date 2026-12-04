"""Difficult synthetic maintenance tasks with independent checks."""

from .corpus import Case


HARD_CASES = (
    Case(
        "sample-resample",
        "Fix the meter report across sample import, interval arithmetic, integration and reporting. "
        "Each sample is (channel, minute, value). Canonicalize channels with strip then casefold. "
        "Only the last input sample at the same canonical channel and minute survives. "
        "A value holds from its minute until the next sample on that channel. It is zero before the first sample. "
        "Return (left, right, totals) for successive half-open buckets covering [start, end), including a short "
        "last bucket and an explicit zero for each requested channel with no contribution. Keys in each totals "
        "dict are unique canonical requested names in lexical order. Ignore samples for other channels. "
        "Require a positive integer width, excluding bool, and reject end < start with ValueError. "
        "Preserve the public APIs, formatting and input data.", {
            "metering/importer.py": """
                def channel_key(channel):
                    return channel.lower()

                def sample_series(rows):
                    series = {}
                    for channel, minute, value in rows:
                        series.setdefault(channel_key(channel), {}).setdefault(minute, value)
                    return {name: sorted(values.items()) for name, values in series.items()}
            """,
            "metering/intervals.py": """
                def overlap(left, right, start, end):
                    return max(0, min(right, end) - max(left, start) + 1)

                def buckets(start, end, width):
                    if width < 0:
                        raise ValueError("invalid width")
                    return [(left, left + width) for left in range(start, end, width)]
            """,
            "metering/sums.py": """
                from metering.intervals import overlap

                def integral(samples, start, end):
                    inside = [(minute, value) for minute, value in samples if start <= minute <= end]
                    return sum(value * overlap(minute, inside[index + 1][0] if index + 1 < len(inside) else end,
                                               start, end)
                               for index, (minute, value) in enumerate(inside))
            """,
            "views/report.py": """
                from metering.importer import sample_series
                from metering.intervals import buckets
                from metering.sums import integral

                def resample(rows, start, end, width, channels):
                    series = sample_series(rows)
                    return [(left, right, {name: integral(series[name], left, right)
                                           for name in channels if name in series})
                            for left, right in buckets(start, end, width)]
            """,
            "views/text.py": """
                from views.report import resample

                def lines(rows, start, end, width, channels):
                    return [f"{left}:{right} " + ", ".join(f"{key}={value}" for key, value in totals.items())
                            for left, right, totals in resample(rows, start, end, width, channels)]
            """,
        }, """
            from random import Random
            from views.report import resample
            from views.text import lines

            def reference(rows, start, end, width, keys):
                result = []
                for left in range(start, end, width):
                    right = min(end, left + width)
                    totals = {}
                    for key in sorted({key.strip().casefold() for key in keys}):
                        total = 0
                        for minute in range(left, right):
                            candidates = [(stamp, order, value) for order, (channel, stamp, value) in enumerate(rows)
                                          if channel.strip().casefold() == key and stamp <= minute]
                            total += max(candidates)[2] if candidates else 0
                        totals[key] = total
                    result.append((left, right, totals))
                return result

            rows = [(" Straße ", -4, 3), ("STRASSE", 0, 7), ("strasse", 0, 4), ("A", 2, -2),
                    (" a ", 3, 10), ("unused", -3, 50)]
            channels = [" Straße ", "A", "strasse", "missing"]
            original = rows[:]
            assert resample(rows, -2, 5, 3, channels) == reference(rows, -2, 5, 3, channels)
            assert rows == original
            assert lines([], 1, 3, 5, [" B ", "a"]) == ["1:3 a=0, b=0"]
            assert resample(rows, 5, 5, 1, channels) == []
            rng = Random(231)
            for _ in range(75):
                rows = [(rng.choice([" A ", "a", "ß", "SS", "B"]), rng.randrange(-8, 15), rng.randrange(-5, 9))
                        for _ in range(20)]
                width = rng.randrange(1, 7)
                assert resample(iter(rows), -3, 12, width, ["A", "b", "Ss", "none"]) == reference(
                    rows, -3, 12, width, ["A", "b", "Ss", "none"])
            for start, end, width in ((0, 2, 0), (0, 2, True), (0, 2, 1.0), (2, 0, 1)):
                try:
                    resample([], start, end, width, [])
                except ValueError:
                    pass
                else:
                    raise AssertionError("invalid bucket range accepted")
        """,
    ),
    Case(
        "stage-invalidation",
        "Fix the build planner used when only selected outputs need rebuilding. The dependency map lists "
        "each node's prerequisites. Determine the full prerequisite closure of the requested targets and "
        "reject missing nodes or cycles within that closure with ValueError, even when the dirty set is empty. "
        "Unrelated or unreachable missing nodes and cycles are ignored. Form the lexicographically smallest "
        "valid topological order of the closure. Return its subsequence consisting of dirty nodes in the "
        "closure together with every transitive consumer of those nodes within the closure. Duplicated "
        "edges or targets add no extra work. Unknown dirty names are ignored. Keep the public functions, "
        "report structure and original input collections unchanged.", {
            "stages/closure.py": """
                def reachable(graph, targets):
                    known = set(targets)
                    for target in targets:
                        known.update(graph.get(target, ()))
                    return known
            """,
            "stages/order.py": """
                def topological(graph, nodes):
                    pending = set(nodes)
                    result = []
                    while pending:
                        eligible = {node for node in pending if not pending.intersection(graph.get(node, ()))}
                        if not eligible:
                            return result
                        result.extend(sorted(eligible))
                        pending.difference_update(eligible)
                    return result
            """,
            "stages/invalidate.py": """
                def affected(graph, nodes, dirty):
                    changed = set(nodes).intersection(dirty)
                    return changed | {node for node in nodes if changed.intersection(graph.get(node, ()))}
            """,
            "buildplan/queue.py": """
                from stages.closure import reachable
                from stages.invalidate import affected
                from stages.order import topological

                def queue(graph, targets, dirty):
                    nodes = reachable(graph, targets)
                    changed = affected(graph, nodes, dirty)
                    return topological(graph, changed)
            """,
            "buildplan/report.py": """
                from buildplan.queue import queue

                def report(graph, targets, dirty):
                    items = queue(graph, targets, dirty)
                    return {"count": len(items), "stages": items}
            """,
        }, """
            from random import Random
            from buildplan.queue import queue
            from buildplan.report import report
            from stages.closure import reachable
            from stages.order import topological

            graph = {"a": (), "b": ("a", "a"), "c": (), "d": ("b", "c"), "x": ("y",), "y": ("x",),
                     "unused": ("missing",)}
            assert queue(graph, ["d", "d"], {"a", "x", "missing"}) == ["a", "b", "d"]
            assert report(graph, ["d"], {"c"}) == {"count": 2, "stages": ["c", "d"]}
            assert topological(graph, reachable(graph, ["d"])) == ["a", "b", "c", "d"]
            assert queue(graph, [], {"x"}) == []
            assert queue(graph, ["d"], set()) == []
            for target in ("unknown", "unused", "x"):
                try:
                    queue(graph, [target], set())
                except ValueError:
                    pass
                else:
                    raise AssertionError(f"invalid reachable graph for {target}")

            def reference(graph, targets, dirty):
                def prerequisites(name):
                    return {name}.union(*(prerequisites(dep) for dep in graph[name]))

                remaining = set().union(*(prerequisites(name) for name in targets))
                result = []
                while remaining:
                    name = min(name for name in remaining if remaining.isdisjoint(graph[name]))
                    if not prerequisites(name).isdisjoint(dirty):
                        result.append(name)
                    remaining.remove(name)
                return result

            rng = Random(302)
            names = list("qzxtabwn")
            for _ in range(80):
                graph = {name: tuple(prior for prior in names[:index] if rng.randrange(3) == 0)
                         for index, name in enumerate(names)}
                targets = rng.sample(names, rng.randrange(len(names) + 1))
                dirty = set(rng.sample(names, rng.randrange(len(names) + 1))) | {"ignored"}
                original = graph.copy()
                assert queue(graph, iter(targets), dirty) == reference(graph, targets, dirty)
                assert graph == original
        """,
    ),
    Case(
        "batch-apportionment",
        "Repair package apportionment. Orders are (region, product, weight). Normalize regions by trimming "
        "and Unicode casefold. Product IDs are opaque and ties use ordinary lexical product ID order. "
        "Combine all weights for duplicate products within a canonical region. A region's budget comes "
        "from the sum of all inventory-map entries with its canonical name. In each region with a positive "
        "weight sum, allocate its whole budget by taking quota floors and assigning remaining units in "
        "decreasing fractional-remainder order. Use exact arithmetic even for very large integers. "
        "For a zero weight sum, every product gets zero; unbudgeted regions act as budget zero. Return "
        "only regions that appear in orders, ordered lexically, with each product present in lexical order. "
        "Weights and budgets must be nonnegative integers excluding bool or raise ValueError, including "
        "budgets for empty regions. Preserve the existing APIs and input data.", {
            "dispatch/parse.py": """
                def region_key(name):
                    return name.lower()

                def quantity(value):
                    if not isinstance(value, int) or value < 0:
                        raise ValueError("invalid amount")
                    return value

                def grouped(rows):
                    groups = {}
                    for region, product, weight in rows:
                        groups.setdefault(region_key(region), {})[product] = quantity(weight)
                    return groups
            """,
            "dispatch/shares.py": """
                def distribute(weights, budget):
                    total = sum(weights.values())
                    return {product: int(budget * weight / total) if total else 0 for product, weight in weights.items()}
            """,
            "dispatch/stock.py": """
                from dispatch.parse import quantity, region_key

                def inventory_map(stock):
                    return {region_key(name): quantity(budget) for name, budget in stock.items()}
            """,
            "supply/service.py": """
                from dispatch.parse import grouped
                from dispatch.shares import distribute
                from dispatch.stock import inventory_map

                def allocate(rows, stock):
                    budgets = inventory_map(stock)
                    return {region: distribute(items, budgets.get(region, 0)) for region, items in grouped(rows).items()}
            """,
            "supply/report.py": """
                from supply.service import allocate

                def overview(rows, stock):
                    return [(region, sum(items.values())) for region, items in allocate(rows, stock).items()]
            """,
        }, """
            from fractions import Fraction
            from random import Random
            from supply.report import overview
            from supply.service import allocate

            def reference(rows, stock):
                budgets = {}
                for city, budget in stock.items():
                    key = city.strip().casefold()
                    budgets[key] = budgets.get(key, 0) + budget
                groups = {}
                for city, product, weight in rows:
                    items = groups.setdefault(city.strip().casefold(), {})
                    items[product] = items.get(product, 0) + weight
                result = {}
                for city, items in sorted(groups.items()):
                    budget = budgets.get(city, 0)
                    total = sum(items.values())
                    ideal = {name: Fraction(budget * weight, total) if total else Fraction(0)
                             for name, weight in items.items()}
                    distributed = {name: int(quota) for name, quota in sorted(ideal.items())}
                    leftovers = budget - sum(distributed.values()) if total else 0
                    order = sorted(ideal, key=lambda name: (distributed[name] - ideal[name], name))
                    for name in order[:leftovers]:
                        distributed[name] += 1
                    result[city] = distributed
                return result

            rows = [(" Straße ", "a", 3), (" STRASSE ", "a", 1), ("strasse", "A", 1),
                    ("B", "z", 0), ("C", "p", 8)]
            stock = {"Straße": 8, "strasse": 2, " B ": 9, "unused": 15}
            before = (rows[:], stock.copy())
            assert allocate(rows, stock) == {"b": {"z": 0}, "c": {"p": 0}, "strasse": {"A": 2, "a": 8}}
            assert overview(rows, stock) == [("b", 0), ("c", 0), ("strasse", 10)]
            assert (rows, stock) == before
            assert allocate([("r", "z", 1), ("r", "a", 1)], {"r": 1}) == {"r": {"a": 1, "z": 0}}
            rng = Random(941)
            for _ in range(65):
                rows = [(rng.choice([" x ", "X", "Y", "y"]), rng.choice("mZabw"),
                         rng.randrange(11) * 10**23 + rng.randrange(20)) for _ in range(22)]
                stock = {"x": rng.randrange(10**32), "X": 41, "y": rng.randrange(10**33)}
                want = reference(rows, stock)
                got = allocate(iter(rows), stock)
                assert got == want and list(got) == list(want)
                assert all(list(got[region]) == list(want[region]) for region in want)
            for bad_rows, bad_stock in (([("x", "a", True)], {}), ([("x", "a", -1)], {}),
                                        ([], {"unused": True}), ([], {"unused": 3.0})):
                try:
                    allocate(bad_rows, bad_stock)
                except ValueError:
                    pass
                else:
                    raise AssertionError("invalid weight or stock was accepted")
        """,
    ),
    Case(
        "revision-overlay",
        "Fix board snapshots and their merge. A revision is (item_id, tick, origin, value). Both item_id "
        "and origin are opaque strings. For each item keep the greatest (tick, origin) in ordinary tuple "
        "order, independently of arrival order. Equal copies of a winning revision deduplicate. Conflicting "
        "values at the winning revision raise ValueError; conflicts at obsolete revisions are ignored. "
        "None is a tombstone; keep tombstones in materialized snapshots and during snapshot overlay so stale "
        "values cannot resurrect. Visible output excludes only tombstones and sorts by opaque item ID. "
        "Zero, False and empty strings are live and distinct values. Accept iterables and preserve initial "
        "records, public signatures, and the published output shape.", {
            "revisions/ranking.py": """
                def version(row):
                    return row[1]
            """,
            "revisions/snapshot.py": """
                from revisions.ranking import version

                def materialize(rows):
                    result = {}
                    for row in rows:
                        item = row[0].strip().lower()
                        if row[3] is not None and (item not in result or version(row) >= version(result[item])):
                            result[item] = row
                    return result
            """,
            "revisions/overlay.py": """
                def overlay(left, right):
                    return {**left, **right}
            """,
            "board/visible.py": """
                def live(snapshot):
                    return [(item, row[3]) for item, row in snapshot.items() if row[3]]
            """,
            "board/api.py": """
                from board.visible import live
                from revisions.overlay import overlay
                from revisions.snapshot import materialize

                def published(left_rows, right_rows):
                    return {"items": live(overlay(materialize(left_rows), materialize(right_rows)))}
            """,
        }, """
            from itertools import permutations
            from random import Random
            from board.api import published
            from board.visible import live
            from revisions.overlay import overlay
            from revisions.snapshot import materialize

            rows = [("Item", 6, "b", 0), ("Item", 6, "a", 3), ("item", 1, "b", False),
                    (" Item ", 7, "a", ""), ("hidden", 6, "z", None), ("hidden", 6, "a", "old")]
            expected = {"items": [(" Item ", ""), ("Item", 0), ("item", False)]}
            for ordering in permutations(rows):
                result = published(iter(ordering[:3]), iter(ordering[3:]))
                assert result == expected and type(result["items"][-1][1]) is bool
            assert materialize(rows)["hidden"] == ("hidden", 6, "z", None)
            first = materialize([("a", 7, "branch", None)])
            second = materialize([("a", 6, "branch", False)])
            assert live(overlay(first, second)) == live(overlay(second, first)) == []
            assert live(first) == []

            stale_conflict = [("a", 1, "x", 1), ("a", 1, "x", 2), ("a", 2, "x", 3)]
            for ordering in permutations(stale_conflict):
                assert materialize(ordering) == {"a": stale_conflict[-1]}
            assert published(stale_conflict[:2], stale_conflict[2:]) == {"items": [("a", 3)]}
            assert published(stale_conflict[2:], stale_conflict[:2]) == {"items": [("a", 3)]}
            for conflicts in ((("a", 2, "x", 1), ("a", 2, "x", 2)),
                              (("a", 2, "x", 0), ("a", 2, "x", False))):
                for operation in (lambda: materialize(conflicts),
                                  lambda: overlay(*(materialize([row]) for row in conflicts))):
                    try:
                        operation()
                    except ValueError:
                        pass
                    else:
                        raise AssertionError("conflicting winning revisions accepted")

            rng = Random(521)
            for _ in range(65):
                rows = [(rng.choice(["alpha", "Alpha", " alpha "]), tick, rng.choice("abZ"),
                         rng.choice([None, 0, False, "", "ready"])) for tick in range(20)]
                left, right = materialize(rows[::2]), materialize(rows[1::2])
                snapshots = (left.copy(), right.copy())
                expected = {key: max((row for row in rows if row[0] == key), key=lambda row: row[1:3])
                            for key in {row[0] for row in rows}}
                assert overlay(left, right) == overlay(right, left) == expected
                assert (left, right) == snapshots
        """,
    ),
    Case(
        "shift-roster",
        "Repair the folding and priority overlay of a cyclic roster. Each row is "
        "(resource, start, end, priority, label); minutes are integer offsets and the cycle has a positive "
        "integer length. Normalize resource names with strip then casefold. Equal endpoints define an "
        "empty row; start > end crosses the cycle boundary; otherwise [start, end) is half-open. "
        "At each minute the highest priority wins, with lexical label order breaking ties in favor of "
        "the smaller label. Return a dict with every distinct requested resource in sorted canonical order, "
        "each mapped to maximal non-idle (start, end, label) spans in ascending order. Merge adjacent "
        "spans with the same label even if their winning rows differ, but keep the cycle boundary. "
        "Reject an invalid cycle length or any endpoint outside [0, cycle] with ValueError; bool is not an "
        "integer input for those fields. Preserve public signatures, reporting and input data.", {
            "roster/intervals.py": """
                def split(start, end, cycle):
                    if min(start, end) < 0:
                        raise ValueError("invalid endpoint")
                    return [(min(start, end), max(start, end))]
            """,
            "roster/priority.py": """
                def choose(active):
                    return min(active)[1] if active else None
            """,
            "roster/segments.py": """
                from roster.priority import choose

                def segment(rows):
                    ends = sorted({point for left, right, _, _ in rows for point in (left, right)})
                    result = []
                    for left, right in zip(ends, ends[1:]):
                        label = choose([(priority, label) for lo, hi, priority, label in rows if lo <= left <= hi])
                        if label is not None:
                            result.append((left, right, label))
                    return result
            """,
            "roster/board.py": """
                from roster.intervals import split
                from roster.segments import segment

                def plan(rows, cycle, resources):
                    groups = {}
                    for resource, start, end, priority, label in rows:
                        groups.setdefault(resource, []).extend(
                            (left, right, priority, label) for left, right in split(start, end, cycle))
                    return {name: segment(groups[name]) for name in resources if name in groups}
            """,
            "display/durations.py": """
                from roster.board import plan

                def summaries(rows, cycle, resources):
                    return [(resource, sum(end - start for start, end, _ in intervals))
                            for resource, intervals in plan(rows, cycle, resources).items()]
            """,
        }, """
            from itertools import groupby
            from random import Random
            from display.durations import summaries
            from roster.board import plan

            def reference(rows, length, names):
                result = {}
                for resource in sorted({name.strip().casefold() for name in names}):
                    labels = []
                    for minute in range(length):
                        active = []
                        for name, start, end, priority, label in rows:
                            if name.strip().casefold() != resource or start == end:
                                continue
                            inside = start <= minute < end if start < end else minute >= start or minute < end
                            if inside:
                                active.append((-priority, label))
                        labels.append(min(active)[1] if active else None)
                    result[resource] = []
                    left = 0
                    for label, group in groupby(labels):
                        right = left + len(list(group))
                        if label is not None:
                            result[resource].append((left, right, label))
                        left = right
                return result

            rows = [(" Desk ", 9, 3, 0, "wrap"), ("desk", 1, 5, 3, "B"),
                    ("DESK", 2, 4, 3, "A"), ("desk", 5, 7, 3, "B"), ("desk", 7, 9, 0, "wrap"),
                    ("desk", 3, 3, 99, "empty")]
            names = ["Desk", " empty ", " DESK "]
            before = (rows[:], names[:])
            assert plan(rows, 12, names) == reference(rows, 12, names)
            assert summaries(rows, 12, names) == [("desk", 12), ("empty", 0)]
            assert (rows, names) == before
            rng = Random(87)
            for _ in range(75):
                rows = [(rng.choice([" A ", "a", "ß", "SS"]), rng.randrange(13), rng.randrange(13),
                         rng.randrange(-2, 5), rng.choice(["a", "b", "c", ""]))
                        for _ in range(20)]
                names = ["a", " C ", "ss", "A"]
                want = reference(rows, 12, names)
                got = plan(iter(rows), 12, iter(names))
                assert got == want and list(got) == list(want)
            for rows, length in (([], True), ([], 0), ([], 2.5), ([("x", 0, 13, 1, "z")], 12),
                                 ([("x", 1, -2, 1, "z")], 12), ([("x", True, 2, 1, "z")], 12)):
                try:
                    plan(rows, length, [])
                except ValueError:
                    pass
                else:
                    raise AssertionError("an invalid roster was accepted")
        """,
    ),
    Case(
        "parcel-routing",
        "Repair the scheduled parcel route finder. A leg is (id, from_stop, to_stop, departure, arrival, carrier). "
        "All IDs are distinct and opaque. Travel may start on a leg departing at or after the requested "
        "minute. Connecting on the same carrier requires no gap; changing carrier requires at least gap "
        "minutes between arrival and departure. Time strictly advances on each leg. Among all usable routes "
        "choose earliest arrival, then fewest carrier changes, then lexically smallest tuple of leg IDs. "
        "Return (arrival, tuple_of_ids), None if unreachable, or (minute, ()) if the origin is the destination. "
        "The gap must be a nonnegative integer excluding bool, and any leg with departure >= arrival is "
        "invalid, even when unreachable. Reject invalid data with ValueError. Keep signatures, input data "
        "and the existing reporting shape.", {
            "carriers/timetable.py": """
                def departures(rows):
                    table = {}
                    for row in rows:
                        table.setdefault(row[1], []).append(row)
                    return {stop: sorted(legs, key=lambda row: row[4]) for stop, legs in table.items()}
            """,
            "carriers/transfer.py": """
                def wait(previous, current, gap):
                    return gap if previous == current else 0
            """,
            "carriers/ordering.py": """
                def rank(arrival, switches, identifiers):
                    return switches, arrival, identifiers
            """,
            "parcel/route.py": """
                from carriers.ordering import rank
                from carriers.timetable import departures
                from carriers.transfer import wait

                def route(rows, origin, destination, minute, gap):
                    pending = [(origin, minute, None, 0, ())]
                    route_rank = None
                    answer = None
                    visited = set()
                    table = departures(rows)
                    while pending:
                        stop, now, carrier, switches, path = pending.pop(0)
                        if stop == destination:
                            score = rank(now, switches, path)
                            if route_rank is None or score < route_rank:
                                route_rank, answer = score, (now, path)
                        elif stop not in visited:
                            visited.add(stop)
                            for identifier, _, next_stop, depart, arrive, next_carrier in table.get(stop, ()):
                                if depart >= now + wait(carrier, next_carrier, gap):
                                    pending.append((next_stop, arrive, next_carrier,
                                                    switches + int(carrier is not None and carrier != next_carrier),
                                                    (*path, identifier)))
                    return answer
            """,
            "parcel/display.py": """
                from parcel.route import route

                def describe(rows, origin, destination, minute, gap):
                    result = route(rows, origin, destination, minute, gap)
                    return None if result is None else {"arrival": result[0], "legs": list(result[1])}
            """,
        }, """
            from functools import lru_cache
            from random import Random
            from parcel.display import describe
            from parcel.route import route

            def reference(rows, start, goal, minute, gap):
                @lru_cache(None)
                def suffix(stop, time, carrier):
                    if stop == goal:
                        return time, 0, ()
                    result = []
                    for identifier, source, target, depart, arrive, next_carrier in rows:
                        change = carrier is not None and carrier != next_carrier
                        if source != stop or depart < time + change * gap:
                            continue
                        next_result = suffix(target, arrive, next_carrier)
                        if next_result is not None:
                            last_time, switches, ids = next_result
                            result.append((last_time, switches + change, (identifier, *ids)))
                    return min(result, default=None)

                result = suffix(start, minute, None)
                return None if result is None else (result[0], result[2])

            rows = [("early", "a", "b", 0, 1, "red"), ("later", "a", "b", 1, 4, "blue"),
                    ("fast", "b", "d", 4, 5, "blue"), ("slow", "b", "d", 8, 11, "red")]
            assert route(rows, "a", "d", 0, 4) == (5, ("later", "fast"))
            assert describe(rows, "a", "d", 0, 0) == {"arrival": 5, "legs": ["later", "fast"]}
            assert route(rows, "a", "missing", 0, 0) is None
            assert route(rows, "a", "a", 9, 1) == (9, ())
            ties = [("z", "a", "d", 3, 8, "one"), ("A", "a", "d", 3, 8, "two"),
                    ("b", "a", "c", 1, 2, "one"), ("k", "c", "d", 2, 8, "two")]
            assert route(ties, "a", "d", 0, 0) == (8, ("A",))
            for invalid_rows, gap in ((rows, -1), (rows, True), (rows, 1.0),
                                      ([("empty", "x", "y", 2, 2, "one")], 0)):
                try:
                    route(invalid_rows, "a", "a", 0, gap)
                except ValueError:
                    pass
                else:
                    raise AssertionError("invalid schedule was accepted")

            rng = Random(935)
            for _ in range(85):
                rows = []
                for index in range(22):
                    source, target = rng.sample("abcd", 2)
                    depart = rng.randrange(15)
                    rows.append((f"p{index:02}", source, target, depart, depart + rng.randrange(1, 5),
                                 rng.choice(["one", "two", "three"])))
                original = rows[:]
                minute, gap = rng.randrange(6), rng.randrange(6)
                assert route(iter(rows), "a", "d", minute, gap) == reference(rows, "a", "d", minute, gap)
                assert rows == original
        """,
    ),
    Case(
        "unicode-phrase-index",
        "Repair phrase search over document titles and aliases. Each document is (id, title, aliases). "
        "IDs are opaque, and the last input record for an identical ID replaces its entire prior document. "
        "For titles, aliases and queries, apply Unicode NFKC, casefold, then NFKC again. Tokens are maximal "
        "runs of alphanumeric characters, with combining marks allowed to continue an existing token. "
        "Every other character is a separator. A phrase must appear as contiguous whole tokens entirely "
        "within a single title or alias; a blank query returns no results. Rank title matches before "
        "alias-only matches, then by lexical opaque ID, with each ID appearing once. Preserve public "
        "signatures and the output shape, accept iterables and leave inputs unchanged.", {
            "phrases/normalize.py": """
                def tokens(text):
                    return tuple(text.lower().split())
            """,
            "phrases/match.py": """
                def contains(words, phrase):
                    return bool(phrase) and set(phrase).issubset(words)
            """,
            "library/index.py": """
                from phrases.normalize import tokens

                def index(documents):
                    result = {}
                    for identifier, title, aliases in documents:
                        key = identifier.strip().lower()
                        result.setdefault(key, (tokens(title), tuple(tokens(alias) for alias in aliases)))
                    return result
            """,
            "library/search.py": """
                from phrases.match import contains
                from phrases.normalize import tokens

                def search(documents, query):
                    phrase = tokens(query)
                    hits = []
                    for identifier, (title, aliases) in documents.items():
                        if contains(title + sum(aliases, ()), phrase):
                            hits.append(identifier)
                    return sorted(hits)
            """,
            "shelf/api.py": """
                from library.index import index
                from library.search import search

                def matches(documents, query):
                    return {"matches": search(index(documents), query)}
            """,
        }, """
            from copy import deepcopy
            import re
            from random import Random
            from library.index import index
            from library.search import search
            from phrases.normalize import tokens
            from shelf.api import matches

            documents = [("01", "Some book", ["Cafe\u0301, au-lait", "Straße"]),
                         ("02", "CAFÉ au lait", []), ("03", "", ["café au", "lait"]),
                         ("04", "lait au café", []), ("05", "CAFE\u0301", ["au lait"]),
                         ("06", "Ｄａｔａ—ﬁle", []), ("07", "İx", []),
                         ("ID", "data file", []), ("id", "data file", []),
                         ("ID", "replacement", []), (" id ", "Data file", [])]
            original = deepcopy(documents)
            assert matches(iter(documents), "café AU lait") == {"matches": ["02", "01"]}
            assert matches(documents, "data file") == {"matches": [" id ", "06", "id"]}
            assert matches(documents, "strasse") == {"matches": ["01"]}
            assert matches(documents, "i\u0307x") == {"matches": ["07"]}
            assert matches(documents, "café la") == {"matches": []}
            assert search(index(documents), "\u0301-_\u0300") == []
            assert tokens(" ①—Straße\u0301__ X ") == ("1", "strassé", "x")
            assert documents == original

            def ascii_reference(documents, query):
                def phrase(text):
                    return " " + " ".join(re.findall("[a-z0-9]+", text.lower())) + " "

                needle = phrase(query)
                if needle == "  ":
                    return []
                latest = {identifier: (title, aliases) for identifier, title, aliases in documents}
                direct = sorted(name for name, (title, _) in latest.items() if needle in phrase(title))
                alternate = sorted(name for name, (_, aliases) in latest.items()
                                   if name not in direct and any(needle in phrase(alias) for alias in aliases))
                return direct + alternate

            rng = Random(174)
            words = ["alpha", "beta", "gamma", "delta", "omega", "5"]
            for _ in range(80):
                def title():
                    return rng.choice(["-", " ", "::", "_"]).join(
                        rng.choice(words) for _ in range(rng.randrange(5)))

                data = [(rng.choice(["A", "a", "B", "b", "x", " y "]), title(), [title(), title()])
                        for _ in range(20)]
                query = title()
                assert matches(data, query)["matches"] == ascii_reference(data, query)
        """,
    ),
    Case(
        "sliding-calibration",
        "Repair calibrated sprite sizing across profile ingestion, interpolation and scaling. Knots are "
        "(profile, position, correction). Profile names trim and Unicode casefold. For repeated canonical "
        "profile and position use the last input correction. Unknown profiles contribute zero. Clamp before "
        "the first knot and after the last and interpolate linearly between consecutive, distinct positions "
        "using exact arithmetic. Compute (base + correction) * numerator / divisor, then round the final "
        "value to the nearest integer, with exact ties away from zero. Keep intermediate amounts exact, "
        "including negative values and arbitrarily large integers. Divisor must be a positive integer "
        "excluding bool or raise ValueError. Preserve public signatures and order of calculation requests, "
        "accept iterables and leave inputs unchanged.", {
            "palettes/profiles.py": """
                def profile_key(raw):
                    return raw.lower()

                def profiles(rows):
                    grouped = {}
                    for profile, position, correction in rows:
                        grouped.setdefault(profile_key(profile), []).append((position, correction))
                    return {profile: sorted(knots) for profile, knots in grouped.items()}
            """,
            "calibrate/curve.py": """
                def offset(knots, position):
                    if not knots:
                        return 0
                    previous = knots[0][1]
                    for x, correction in knots:
                        if x > position:
                            break
                        previous = correction
                    return previous
            """,
            "calibrate/rounding.py": """
                def nearest(value):
                    return int(value)
            """,
            "canvas/scaling.py": """
                from calibrate.curve import offset
                from calibrate.rounding import nearest
                from palettes.profiles import profile_key

                def scale(table, profile, position, base, numerator, divisor):
                    correction = offset(table.get(profile_key(profile), ()), position)
                    return nearest(base * numerator / divisor) + nearest(correction)
            """,
            "canvas/batch.py": """
                from canvas.scaling import scale
                from palettes.profiles import profiles

                def calculate(rows, requests):
                    table = profiles(rows)
                    return [scale(table, *request) for request in requests]
            """,
        }, """
            from fractions import Fraction
            from random import Random
            from canvas.batch import calculate
            from canvas.scaling import scale
            from palettes.profiles import profiles

            def reference(rows, requests):
                offsets = {}
                for profile, point, value in rows:
                    offsets.setdefault(profile.strip().casefold(), {})[point] = value
                result = []
                for profile, point, base, numerator, divisor in requests:
                    values = offsets.get(profile.strip().casefold(), {})
                    if not values:
                        correction = Fraction(0)
                    else:
                        bracket = min(max(point, min(values)), max(values))
                        lo = max(x for x in values if x <= bracket)
                        hi = min(x for x in values if x >= bracket)
                        if lo == hi:
                            correction = Fraction(values[lo])
                        else:
                            correction = Fraction(values[lo] * (hi - bracket) + values[hi] * (bracket - lo), hi - lo)
                    exact = (base + correction) * Fraction(numerator, divisor)
                    candidates = [exact.numerator // exact.denominator, exact.numerator // exact.denominator + 1]
                    result.append(min(candidates, key=lambda integer: (abs(exact - integer), -abs(integer))))
                return result

            rows = [(" ICE ", 0, -3), ("ice", 6, 8), ("ICE", 6, 6), ("ice", 6, 4), ("ß", 9, -1)]
            requests = [("ice", 3, 0, 3, 1), ("ICE", 20, 1, 1, 2), (" ice ", -3, 0, 1, 2),
                        ("new", 1, -3, 1, 2), ("ss", 9, 0, 1, 2), ("ice", 6, 10**32 + 1, 1, 2)]
            before = (rows[:], requests[:])
            assert calculate(rows, requests) == reference(rows, requests)
            assert calculate([], [("x", 1, 1, 1, 2), ("x", 1, -1, 1, 2)]) == [1, -1]
            assert scale(profiles(rows), "ice", 3, 0, 3, 1) == 2
            assert (rows, requests) == before
            rng = Random(849)
            for _ in range(70):
                rows = [(rng.choice([" A ", "a", "SS", "ß", "C"]), rng.randrange(-8, 9),
                         rng.randrange(-17, 18)) for _ in range(22)]
                requests = [(rng.choice(["a", "ss", "C", "absent"]), rng.randrange(-10, 11),
                             rng.choice([1, 10**30]) * rng.randrange(-12, 13), rng.randrange(-4, 5),
                             rng.randrange(1, 10)) for _ in range(18)]
                assert calculate(iter(rows), iter(requests)) == reference(rows, requests)
            for bad in (0, -1, True, 1.0):
                try:
                    calculate([], [("x", 0, 1, 1, bad)])
                except ValueError:
                    pass
                else:
                    raise AssertionError("an invalid divisor was accepted")
        """,
    ),
)
