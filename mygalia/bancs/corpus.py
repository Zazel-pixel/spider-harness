"""Synthetic coding tasks. The oracle is mounted outside the editable project."""

from dataclasses import dataclass
from textwrap import dedent


@dataclass(frozen=True)
class Case:
    slug: str
    task: str
    files: dict[str, str | bytes]
    check: str

    def sources(self):
        return {name: content if isinstance(content, bytes) else dedent(content).lstrip()
                for name, content in self.files.items()}

    def oracle(self):
        return "import sys\nsys.path.insert(0, '/work')\n" + dedent(self.check).lstrip()


CASES = (
    Case("quantity", "Fix inventory.units quantity to round requested items up to complete packs. "
         "Reject nonpositive pack sizes with ValueError. Preserve zero quantities.", {
        "inventory.py": """
            def units(quantity, pack):
                return quantity // pack * pack
        """,
        "receipt.py": """
            from inventory import units

            def label(quantity, pack):
                return f"{units(quantity, pack)} items"
        """,
    }, """
        from inventory import units
        from receipt import label
        for pack in (1, 2, 5, 7):
            for n in range(20):
                expected = ((n + pack - 1) // pack) * pack
                assert units(n, pack) == expected, f"units({n}, {pack}) should return {expected}"
        assert label(6, 5) == "10 items"
        for pack in (0, -4):
            try:
                units(1, pack)
            except ValueError:
                pass
            else:
                raise AssertionError("invalid pack size accepted")
    """),
    Case("directory-discount", "The receipt pricing applies a percentage promotion to the price twice. "
         "Trace calculations through checkout, offers and money. Fix it so the promotion is applied once, "
         "shipping stays undiscounted, and a subtotal of zero still pays shipping. Preserve the existing APIs.", {
        "checkout/receipt.py": """
            from offers.promotion import savings
            from money.arithmetic import apply_savings

            def total(subtotal_cents, percentage, shipping_cents):
                discount = savings(subtotal_cents, percentage)
                return apply_savings(subtotal_cents - discount, discount) + shipping_cents
        """,
        "offers/promotion.py": """
            from money.arithmetic import percentage_amount

            def savings(subtotal_cents, percentage):
                return percentage_amount(subtotal_cents, percentage)
        """,
        "money/arithmetic.py": """
            def percentage_amount(cents, percentage):
                return cents * percentage // 100

            def apply_savings(cents, savings):
                return max(0, cents - savings)
        """,
        "offers/banner.py": """
            def badge(percentage):
                return f"Save {percentage}%"
        """,
    }, """
        from checkout.receipt import total
        from offers.promotion import savings
        for cents in (0, 1, 39, 197, 2000, 100000):
            for percent in (0, 1, 19, 50, 100):
                for shipping in (0, 9, 200):
                    expected = cents - cents * percent // 100 + shipping
                    assert total(cents, percent, shipping) == expected, f"total({cents}, {percent}, {shipping}) should return {expected}"
                assert savings(cents, percent) == cents * percent // 100
    """),
    Case("group-name", "Make group slugs case-insensitive throughout the import and lookup paths. "
         "Trim whitespace, normalize with Unicode casefold, merge items with equivalent group names "
         "in insertion order, and keep the existing public interfaces.", {
        "catalog/groups.py": """
            def canonical(name):
                return name.strip()

            def add(index, raw_name, item):
                index.setdefault(canonical(raw_name), []).append(item)
        """,
        "catalog/importer.py": """
            from catalog.groups import add

            def load(rows):
                index = {}
                for group, item in rows:
                    add(index, group, item)
                return index
        """,
        "query/lookup.py": """
            def items(index, raw_group):
                return list(index.get(raw_group.strip().lower(), ()))
        """,
    }, """
        from catalog.groups import canonical
        from catalog.importer import load
        from query.lookup import items
        index = load([(" Main ", 1), ("MAIN", 2), ("Straße", 3), ("STRASSE", 4), ("Greek Σ", 5)])
        assert canonical("  Straße  ") == "strasse"
        assert set(index) == {"main", "strasse", "greek σ"}
        assert items(index, " mAiN") == [1, 2]
        assert items(index, "straße ") == [3, 4]
        assert items(index, "greek ς") == [5]
        assert items(index, "none") == []
        items(index, "main").append(6)
        assert items(index, "main") == [1, 2]
    """),
    Case("event-window", "Fix the event report across parsing, selection and aggregation. "
         "A window includes start and excludes end. Duplicate event IDs count only once, keeping the "
         "first event from the input even if it is outside the window. Return counts per category.", {
        "events/parse.py": """
            def records(rows):
                for row in rows:
                    identifier, category, minute = row.split(",")
                    yield identifier, category, int(minute)
        """,
        "events/window.py": """
            def within(minute, start, end):
                return start <= minute <= end
        """,
        "reports/count.py": """
            from events.parse import records
            from events.window import within

            def counts(rows, start, end):
                result = {}
                for identifier, category, minute in records(rows):
                    if within(minute, start, end):
                        result[category] = result.get(category, 0) + 1
                return result
        """,
    }, """
        from reports.count import counts
        from events.window import within
        assert within(2, 2, 4) and not within(4, 2, 4) and not within(1, 2, 4)
        assert counts(iter(["i,a,0", "i,b,4", "j,b,3", "j,z,3", "k,b,5", "l,a,4"]), 3, 5) == {"b": 1, "a": 1}
        assert counts(["a,x,-2", "b,y,-1", "c,x,0"], -2, 0) == {"x": 1, "y": 1}
        assert counts(["a,x,0"], 0, 0) == {}
        assert counts([], 0, 5) == {}
    """),
)
