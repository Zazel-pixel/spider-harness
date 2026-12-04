from contextlib import nullcontext
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mygalia.sandbox import Sandbox


class SandboxProtectionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.parent = Path(directory.name).resolve()
        self.root = self.parent / "workspace"
        self.root.mkdir()
        self.sandbox = object.__new__(Sandbox)
        self.sandbox.executable = "/usr/bin/bwrap"

    def put(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def fixture(self):
        dotenv = self.put(".env", "synthetic environment placeholder")
        key = self.put("nested/.ssh/demo", "synthetic SSH placeholder")
        self.put("nested/tls.pem", "synthetic TLS placeholder")
        self.put(".git/config", "synthetic repository metadata")
        self.put(".git/credentials.txt", "synthetic credential placeholder")
        shared = self.parent / "shared-git-object"
        shared.write_text("synthetic object linked from another repository")
        (self.root / ".git/objects").mkdir()
        os.link(shared, self.root / ".git/objects/shared")
        self.put(".spider/map.txt", "synthetic analysis metadata")
        self.put("notes.txt", "ordinary text")
        os.link(key, self.root / "nested/key-alias.txt")
        os.link(dotenv, self.root / "file-alias.txt")
        os.link(self.root / "notes.txt", self.root / "ordinary-alias.txt")
        (self.root / "file-link.txt").symlink_to(".env")
        (self.root / "directory-link").symlink_to("nested/.ssh", target_is_directory=True)

    def test_planner_masks_protected_names_and_aliases_without_file_reads(self):
        self.fixture()
        with patch.object(Path, "open", side_effect=AssertionError("planner opened a file")), \
                patch("mygalia.sandbox.os.open", side_effect=AssertionError("planner opened a file")):
            argv = self.sandbox.command(self.root, ["/usr/bin/true"], write=True)
        for name in (".env", "nested/tls.pem", ".git/credentials.txt", "nested/key-alias.txt", "file-alias.txt"):
            index = argv.index(f"/work/{name}")
            self.assertEqual(argv[index - 2:index], ["--ro-bind", "/dev/null"])
        index = argv.index("/work/nested/.ssh")
        self.assertEqual(argv[index - 1:index + 3], ["--tmpfs", "/work/nested/.ssh", "--remount-ro", "/work/nested/.ssh"])
        self.assertNotIn("/work/nested/.ssh/demo", argv)
        self.assertNotIn("/work/ordinary-alias.txt", argv)
        self.assertNotIn("/work/file-link.txt", argv)
        self.assertNotIn("/work/directory-link", argv)
        for name in (".git", ".spider"):
            index = argv.index(f"/work/{name}")
            self.assertEqual(argv[index - 2:index], ["--ro-bind", str(self.root / name)])

    def test_refuses_unaccounted_links_and_sensitive_symlinks_before_launch(self):
        ordinary = self.put("ordinary.txt", "synthetic shared file")
        external = self.parent / "external.txt"
        os.link(ordinary, external)
        with patch("mygalia.sandbox.subprocess.run") as launch:
            with self.assertRaisesRegex(RuntimeError, "unverified hard-link"):
                self.sandbox.run(self.root, ["/usr/bin/true"], write=True)
            external.unlink()
            (self.root / ".env").symlink_to(ordinary.name)
            with self.assertRaisesRegex(RuntimeError, "sensitive symlink"):
                self.sandbox.run(self.root, ["/usr/bin/true"], write=True)
            launch.assert_not_called()

    def test_external_links_are_allowed_only_for_ordinary_read_only_metadata(self):
        self.fixture()
        shared = self.root / ".git/objects/shared"
        self.sandbox.command(self.root, ["/usr/bin/true"], write=True)
        outside = self.parent / "sensitive-alias.txt"
        os.link(self.root / ".git/credentials.txt", outside)
        with self.assertRaisesRegex(RuntimeError, "unverified hard-link"):
            self.sandbox.command(self.root, ["/usr/bin/true"], write=False)
        outside.unlink()
        os.link(shared, self.root / "writable-object-alias")
        with self.assertRaisesRegex(RuntimeError, "unverified hard-link"):
            self.sandbox.command(self.root, ["/usr/bin/true"], write=True)

    def test_refuses_supplemental_workspace_aliases_and_overlays(self):
        file = self.put("safe.txt", "synthetic file")
        support = self.parent / "helper.py"
        support.write_text("pass\n")
        for source, target in ((file, "/helper"), (self.parent, "/alias"), (support, "/work/overlay"),
                               (support, "//work/overlay")):
            with self.subTest(target=target), self.assertRaisesRegex(RuntimeError, "supplemental mount"):
                self.sandbox.command(self.root, ["/usr/bin/true"], write=True, mounts=((source, target),))

    def test_refuses_a_protected_inode_seen_inside_a_supplemental_tree(self):
        protected = self.put(".env", "synthetic value")
        support = self.parent / "support"
        support.mkdir()
        metadata = protected.stat()
        read_directory = os.scandir

        def scan(path):
            if Path(path) == support:
                return nullcontext(iter([SimpleNamespace(stat=lambda **_options: metadata)]))
            return read_directory(path)

        with patch("mygalia.sandbox.os.scandir", side_effect=scan), \
                self.assertRaisesRegex(RuntimeError, "supplemental mount would expose another workspace view"):
            self.sandbox.command(self.root, ["/usr/bin/true"], write=True, mounts=((support, "/support"),))

    def test_scan_bounds_fail_closed(self):
        self.fixture()
        with patch("mygalia.sandbox._MAX_PROTECTION_ENTRIES", 1), \
                patch("mygalia.sandbox.subprocess.run") as launch:
            with self.assertRaisesRegex(RuntimeError, "protection scan exceeds"):
                self.sandbox.run(self.root, ["/usr/bin/true"])
            launch.assert_not_called()

    def test_bubblewrap_hides_contents_in_read_only_and_writable_workspaces(self):
        try:
            sandbox = Sandbox()
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))
        self.fixture()
        support = self.parent / "support"
        support.mkdir()
        (support / "help.txt").write_text("synthetic external helper")
        script = dedent('''
            from pathlib import Path
            import sys

            for name in ('.env', 'nested/tls.pem', '.git/credentials.txt', 'file-alias.txt',
                         'nested/key-alias.txt', 'file-link.txt'):
                try:
                    contents = Path(name).read_bytes()
                except PermissionError:
                    continue
                assert contents == b'', name
            for name in ('nested/.ssh/demo', 'directory-link/demo'):
                assert not Path(name).exists(), name
            assert Path('.git/config').read_text() == 'synthetic repository metadata'
            assert Path('.git/objects/shared').read_text() == 'synthetic object linked from another repository'
            assert Path('.spider/map.txt').read_text() == 'synthetic analysis metadata'
            assert Path('ordinary-alias.txt').read_text() == 'ordinary text'
            assert Path('/support/help.txt').read_text() == 'synthetic external helper'

            def no_write(name):
                try:
                    Path(name).write_text('must stay outside protected content')
                except OSError:
                    return
                raise AssertionError(name)

            no_write('.git/config')
            no_write('.git/objects/shared')
            no_write('.spider/map.txt')
            no_write('nested/.ssh/new-file')
            if sys.argv[1] == 'rw':
                Path('notes.txt').write_text('changed ordinary text')
                try:
                    Path('.env').write_text('write only to the mask if supported')
                except OSError:
                    pass
            else:
                no_write('notes.txt')
        ''')
        for writable in (False, True):
            with self.subTest(writable=writable):
                result = sandbox.run(self.root, ["/usr/bin/python3", "-BI", "-c", script, "rw" if writable else "ro"],
                                     write=writable, mounts=((support, "/support"),))
                self.assertEqual(result.code, 0, result.output)
        self.assertEqual((self.root / ".env").read_text(), "synthetic environment placeholder")
        self.assertEqual((self.root / "nested/.ssh/demo").read_text(), "synthetic SSH placeholder")
        self.assertEqual((self.root / "notes.txt").read_text(), "changed ordinary text")
        self.assertFalse((self.root / "nested/.ssh/new-file").exists())

    def test_writable_worker_keeps_existing_tests_and_aliases_read_only(self):
        try:
            sandbox = Sandbox()
            sandbox.check()
        except RuntimeError as error:
            self.skipTest(str(error))
        existing = self.put("tests/test_stock.py", "existing assertions\n")
        os.link(existing, self.root / "ordinary.txt")
        (self.root / "test-link").symlink_to("tests/test_stock.py")
        app = self.put("stock.py", "draft implementation\n")
        script = dedent('''
            from pathlib import Path

            def must_fail(action):
                try:
                    action()
                except OSError:
                    return
                raise AssertionError('The test changed')

            for name in ('tests/test_stock.py', 'ordinary.txt', 'test-link'):
                path = Path(name)
                assert path.read_text() == 'existing assertions\\n'
                must_fail(lambda: path.write_text('mutated assertions'))
                # The symlink itself may be removed, but its target stays immutable.
                if not path.is_symlink():
                    replacement = Path('replacement.txt')
                    replacement.write_text('mutated assertions')
                    must_fail(lambda: replacement.replace(path))

            Path('stock.py').write_text('updated implementation\\n')
            Path('tests/test_added.py').write_text('new assertions\\n')
        ''')
        run = sandbox.run(self.root, ["/usr/bin/python3", "-BI", "-c", script], write=True, protect_tests=True)
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(existing.read_text(), "existing assertions\n")
        self.assertEqual(app.read_text(), "updated implementation\n")
        self.assertEqual((self.root / "tests/test_added.py").read_text(), "new assertions\n")

        run = sandbox.run(self.root, ["/usr/bin/python3", "-BI", "-c",
                                     "from pathlib import Path; Path('tests/test_stock.py').write_text('approved edit')"],
                          write=True, protect_tests=False)
        self.assertEqual(run.code, 0, run.output)
        self.assertEqual(existing.read_text(), "approved edit")


if __name__ == "__main__":
    unittest.main()
