from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from catalogue import CatalogError
from catalogue.io import load_events, load_seed


class InputTests(unittest.TestCase):
    def test_seed_rejects_repeated_objects(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "seed.json"
            path.write_text('[{"code":"DR-099","collection":"drawings"},'
                            '{"code":"DR-099","collection":"prints"}]', encoding="utf-8")
            with self.assertRaises(CatalogError):
                load_seed(path)

    def test_reader_ignores_blank_lines(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "events.jsonl"
            path.write_text('\n{"id":"accepted","op":"approve","code":"DR-099","revision":1}\n\n', encoding="utf-8")
            self.assertEqual([item.id for item in load_events(path)], ["accepted"])
