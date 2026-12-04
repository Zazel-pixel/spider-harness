import unittest

from archive_registry import ArchiveError, Registry


def ids(page):
    return [record["archive_id"] for record in page["records"]]


class RegistryTests(unittest.TestCase):
    def test_collection_and_withdrawal(self):
        with Registry(":memory:") as registry:
            registry.add("arc-east", "east", "scan", "2026-03-22T11:00:00Z", "New receipt")
            registry.add("arc-old", "east", "scan", "2026-03-22T10:00:00Z", "Old receipt", withdrawn=True)
            registry.add("arc-west", "west", "audio", "2026-03-22T09:00:00Z", "Oral record")
            self.assertEqual(ids(registry.page(collection="east")), ["arc-east"])
            self.assertEqual(ids(registry.page(collection="east", include_withdrawn=True)), ["arc-east", "arc-old"])

    def test_backdated_entry_does_not_change_open_export(self):
        with Registry(":memory:") as registry:
            registry.add("arc-first", "north", "scan", "2026-03-22T11:00:00Z", "First")
            registry.add("arc-second", "north", "scan", "2026-03-22T09:00:00Z", "Second")
            first = registry.page(limit=1)
            registry.add("arc-late", "north", "scan", "2026-03-22T10:00:00Z", "Late intake")
            self.assertEqual(ids(registry.page(cursor=first["next_cursor"])), ["arc-second"])

    def test_equal_timestamp_slots(self):
        with Registry(":memory:") as registry:
            for suffix in ("B", "A", "C"):
                registry.add("arc-" + suffix, "south", "film", "2026-03-23T09:00:00Z", suffix)
            first = registry.page(collection="south", limit=1)
            self.assertEqual(ids(first), ["arc-C"])
            self.assertEqual(ids(registry.page(collection="south", cursor=first["next_cursor"])), ["arc-B", "arc-A"])

    def test_duplicate_does_not_change_title(self):
        with Registry(":memory:") as registry:
            registry.add("arc-keep", "east", "scan", "2026-03-22T11:00:00Z", "Original")
            with self.assertRaises(ArchiveError):
                registry.add("arc-keep", "east", "scan", "2026-03-22T11:00:00Z", "Replacement")
            self.assertEqual(registry.page()["records"][0]["title"], "Original")
