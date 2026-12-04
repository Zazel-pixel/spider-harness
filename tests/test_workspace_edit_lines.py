from hashlib import sha256
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mygalia.workspace import Workspace, source_lines


class WorkspaceEditLinesTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.file = self.root / "module.py"
        self.workspace = Workspace(self.root)

    def edit(self, before, start, end, new):
        self.file.write_bytes(before)
        return self.workspace.edit_lines(self.file.name, start, end, new, expected_digest=sha256(before).hexdigest())

    def test_inclusive_range_replaces_only_the_requested_duplicate(self):
        before = b"step()\nrepeat()\nrepeat()\nfinish()\n"
        self.assertEqual(self.edit(before, 2, 2, "nouvelle_étape()"), "Edited")
        self.assertEqual(self.file.read_bytes(), "step()\nnouvelle_étape()\nrepeat()\nfinish()\n".encode())
        self.edit(before, 2, 3, "once()\n")
        self.assertEqual(self.file.read_bytes(), b"step()\nonce()\nfinish()\n")

    def test_preserves_crlf_and_the_unterminated_last_line(self):
        self.edit(b"a\r\nb\r\nc\r\n", 2, 2, "B\nC")
        self.assertEqual(self.file.read_bytes(), b"a\r\nB\r\nC\r\nc\r\n")
        self.edit(b"a\r\nb", 2, 2, "B\r\nC\n")
        self.assertEqual(self.file.read_bytes(), b"a\r\nB\r\nC")
        self.edit(b"a\nb\r\nc", 2, 2, "B")
        self.assertEqual(self.file.read_bytes(), b"a\nB\r\nc")

    def test_only_physical_line_endings_split_source(self):
        text = "a\r\nb\rc\n\n"
        self.assertEqual(source_lines(text), ["a", "b", "c", ""])
        self.assertEqual(source_lines(text, keepends=True), ["a\r\n", "b\r", "c\n", "\n"])
        self.assertEqual(source_lines(""), [])
        self.assertEqual(source_lines("x\u2028y"), ["x\u2028y"])

    def test_unicode_literal_preserves_physical_line_numbers_and_bytes(self):
        before = 'message = "avant\u2028après"\r\nflag = False'.encode()
        replacement = 'label = "été\u2028hiver"'
        self.edit(before, 2, 2, replacement)
        self.assertEqual(self.file.read_bytes(), ('message = "avant\u2028après"\r\n' + replacement).encode())
        self.assertEqual(self.workspace.read(self.file.name),
                         'Lines 1-2 of 2.\n1: message = "avant\u2028après"\n2: ' + replacement)
        self.assertEqual(self.workspace.search("après"), 'module.py:1: message = "avant\u2028après"')
        self.assertEqual(self.workspace.search("hiver"), 'module.py:2: ' + replacement)

    def test_empty_replacement_deletes_complete_lines(self):
        self.edit(b"a\r\nb\r\nc", 2, 2, "")
        self.assertEqual(self.file.read_bytes(), b"a\r\nc")
        self.edit(b"a\r\nb", 2, 2, "")
        self.assertEqual(self.file.read_bytes(), b"a\r\n")
        self.edit(b"a\nb", 1, 2, "")
        self.assertEqual(self.file.read_bytes(), b"")

    def test_bad_ranges_sizes_noops_and_utf8_are_rejected(self):
        invalid = (
            (b"a\nb", 0, 1, "Z"), (b"a\nb", 2, 1, "Z"), (b"a\nb", 1, 3, "Z"),
            (b"a\nb", True, 2, "Z"), (b"a\nb", 1, False, "Z"), (b"a\nb", 1.0, 2, "Z"),
            (b"a\nb", "1", 2, "Z"), (b"", 1, 1, "Z"),
            (b"a\nb", 2, 2, "é" * 4001), (b"a\r\nb", 1, 1, "B\n" * 3000),
            (b"a" * 8001, 1, 1, "Z"), (b"a\nb", 1, 1, "a\n"),
            (b"a\n\xff", 1, 1, "Z"), (b"a\nb", 1, 2, b"Z"),
        )
        for before, start, end, new in invalid:
            with self.subTest(source_size=len(before), start=start, end=end, new_type=type(new).__name__):
                with self.assertRaises(ValueError):
                    self.edit(before, start, end, new)
                self.assertEqual(self.file.read_bytes(), before)

    def test_requires_the_complete_source_digest(self):
        original = b"old\nunchanged selected line"
        current = b"new\nunchanged selected line"
        self.file.write_bytes(current)
        with self.assertRaisesRegex(ValueError, "source revision"):
            self.workspace.edit_lines(self.file.name, 2, 2, "Z", expected_digest=sha256(original).hexdigest())
        for digest in (None, "0" * 63, "z" * 64, 10):
            with self.subTest(digest=digest), self.assertRaisesRegex(ValueError, "SHA-256"):
                self.workspace.edit_lines(self.file.name, 2, 2, "Z", expected_digest=digest)
        self.assertEqual(self.file.read_bytes(), current)

    def test_rejects_protected_paths_and_respects_the_explicit_test_flag(self):
        before = b"a\n"
        digest = sha256(before).hexdigest()
        self.file.write_bytes(before)
        for name in (".env", "test_example.py"):
            (self.root / name).write_bytes(before)
        (self.root / "alias.py").symlink_to(self.file)
        for name in (".env", "test_example.py", "alias.py", "../outside.py"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.workspace.edit_lines(name, 1, 1, "Z", expected_digest=digest)
        Workspace(self.root, test_edits=True).edit_lines("test_example.py", 1, 1, "Z", expected_digest=digest)
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual((self.root / "test_example.py").read_bytes(), b"Z\n")

    def test_rechecks_concurrent_changes_without_overwriting_them(self):
        before = b"a\nb\n"
        staged = b"a\nexternal update\n"
        original_chmod = Path.chmod

        def mutate(temporary, mode):
            original_chmod(temporary, mode)
            self.file.write_bytes(staged)

        with patch.object(Path, "chmod", new=mutate), self.assertRaisesRegex(RuntimeError, "File changed"):
            self.edit(before, 1, 1, "Z")
        self.assertEqual(self.file.read_bytes(), staged)
        self.assertEqual(list(self.root.iterdir()), [self.file])

    def test_preserves_permissions_for_line_and_exact_edits(self):
        self.file.touch(mode=0o640)
        self.edit(b"a\r\nb", 1, 1, "X")
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o640)
        self.workspace.edit(self.file.name, "X\nb", "Z\nb")
        self.assertEqual(self.file.read_bytes(), b"Z\r\nb")
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o640)


if __name__ == "__main__":
    unittest.main()
