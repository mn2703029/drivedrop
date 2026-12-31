# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""The backing store must operate exclusively under the pre-mount directory fd."""
import errno
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from drivedrop import backing


class BackingTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root, self.outside = base / "local", base / "other"
        self.root.mkdir()
        self.outside.mkdir()
        self.fd = os.open(self.root, os.O_DIRECTORY | os.O_PATH)
        self.addCleanup(os.close, self.fd)
        self.store = backing.Backing(self.fd)

    def test_borrows_premount_fd_without_revisiting_original_path(self):
        original = self.root.with_name("original")
        self.root.rename(original)
        self.root.mkdir()
        (self.root / "new").write_bytes(b"leave alone")
        with os.fdopen(self.store.create(("old",), 0o600), "wb") as output:
            output.write(b"backing")
        self.assertEqual(self.store.names(()), ["old"])
        self.assertEqual((original / "old").read_bytes(), b"backing")
        self.assertEqual(list(self.root.iterdir()), [self.root / "new"])
        self.assertTrue(os.path.samestat(self.store.stat(()), os.fstat(self.fd)))
        with (original / "old").open("rb") as stream, self.assertRaises(NotADirectoryError):
            backing.Backing(stream.fileno())

    def test_create_open_append_truncate_and_exclusive_create(self):
        self.store.mkdir(("foì",), 0o700)
        path = ("foì", ".hello")
        with os.fdopen(self.store.create(path, 0o6600), "r+b") as f:
            self.assertFalse(os.get_inheritable(f.fileno()))
            f.write(b"first")
            f.seek(0)
            self.assertEqual(f.read(), b"first")
        self.assertEqual(stat.S_IMODE(self.store.stat(path).st_mode), 0o600)
        self.assertEqual(self.store.names(("foì",)), [".hello"])
        with self.assertRaises(FileExistsError):
            self.store.create(path, 0o600)
        with os.fdopen(self.store.open(path, os.O_WRONLY | os.O_APPEND), "wb") as f:
            f.seek(0)
            f.write(b"+second")
        with os.fdopen(self.store.open(path, os.O_RDONLY), "rb") as f:
            self.assertFalse(os.get_inheritable(f.fileno()))
            self.assertEqual(f.read(), b"first+second")
        with os.fdopen(self.store.open(path, os.O_RDWR | os.O_TRUNC), "r+b") as f:
            self.assertEqual(f.read(), b"")
        self.assertEqual(self.store.stat(path).st_size, 0)

    def test_open_never_creates_and_only_opens_regular_files(self):
        for flags in [os.O_RDONLY, os.O_WRONLY, os.O_RDWR | os.O_TRUNC]:
            with self.subTest(flags=flags), self.assertRaises(FileNotFoundError):
                self.store.open(("missing",), flags)
        self.assertEqual(self.store.names(()), [])
        self.store.mkdir(("dir",), 0o700)
        with self.assertRaises(OSError):
            self.store.open(("dir",), os.O_RDONLY)
        (self.root / "file").write_bytes(b"payload")
        for flags in [os.O_CREAT, os.O_EXCL, os.O_PATH, os.O_DIRECTORY, os.O_TRUNC,
                      os.O_ACCMODE]:
            with self.subTest(flags=flags), self.assertRaises(OSError):
                self.store.open(("file",), flags)
        self.assertEqual((self.root / "file").read_bytes(), b"payload")

    def test_rename_unlink_and_rmdir(self):
        self.store.mkdir(("dir",), 0o700)
        (self.root / "item").write_bytes(b"data")
        self.store.rename(("item",), ("dir", "item2"))
        self.store.rename(("dir",), ("renamed",))
        self.assertEqual(self.store.names(("renamed",)), ["item2"])
        self.assertEqual(self.store.stat(("renamed", "item2")).st_size, 4)
        with self.assertRaises(OSError):
            self.store.rmdir(("renamed",))
        with self.assertRaises(IsADirectoryError):
            self.store.unlink(("renamed",))
        with self.assertRaises(NotADirectoryError):
            self.store.rmdir(("renamed", "item2"))
        self.store.unlink(("renamed", "item2"))
        self.store.rmdir(("renamed",))
        self.assertEqual(self.store.names(()), [])

    def test_rename_never_replaces_files_directories_or_links(self):
        (self.root / "source").write_bytes(b"new")
        (self.root / "target").write_bytes(b"old")
        (self.root / "link").symlink_to(self.root / "missing")
        (self.root / "dir1").mkdir()
        (self.root / "dir2").mkdir()
        for source, target in [("source", "target"), ("source", "link"), ("dir1", "dir2")]:
            with self.subTest(target=target), self.assertRaises(FileExistsError):
                self.store.rename((source,), (target,))
        self.assertEqual((self.root / "source").read_bytes(), b"new")
        self.assertEqual((self.root / "target").read_bytes(), b"old")
        self.assertTrue((self.root / "link").is_symlink())
        self.assertTrue((self.root / "dir1").is_dir())

    def test_descriptor_metadata_on_files_and_directories(self):
        (self.root / "file").touch()
        (self.root / "dir").mkdir()
        for name in ("file", "dir"):
            with self.subTest(name=name):
                path = (name,)
                self.store.chmod(path, 0)
                self.assertEqual(stat.S_IMODE(self.store.stat(path).st_mode), 0)
                self.store.chmod(path, 0o7700)
                self.assertEqual(stat.S_IMODE(self.store.stat(path).st_mode), 0o700)
                timestamps = (1_649_070_123_000_000_001, 1_649_070_999_023_456_789)
                self.store.utimens(path, timestamps)
                info = self.store.stat(path)
                self.assertEqual((info.st_atime_ns, info.st_mtime_ns), timestamps)
                self.store.utimens(path, None)

    def mutations_and_open(self, path):
        return [
            (self.store.open, path, os.O_RDWR | os.O_TRUNC),
            (self.store.create, path, 0o600),
            (self.store.mkdir, path, 0o700),
            (self.store.chmod, path, 0o400),
            (self.store.utimens, path, (0, 0)),
            (self.store.rename, path, ("destination",)),
            (self.store.rename, ("source",), path),
            (self.store.rmdir, path),
            (self.store.unlink, path),
        ]

    def test_reject_root_modification_and_malformed_components(self):
        (self.root / "source").touch()
        for path in [(), ("",), ("..",), ("a", "."), ("./x",), ("/tmp",),
                     ("file\0suffix",), (b"bytes",), (None,), "file", ["file"]]:
            calls = self.mutations_and_open(path)
            if path != ():
                calls.extend([(self.store.stat, path), (self.store.names, path)])
            for func, *args in calls:
                with self.subTest(path=path, func=func.__name__), self.assertRaises(OSError) as err:
                    func(*args)
                self.assertEqual(err.exception.errno, errno.EINVAL)
        self.assertEqual(self.store.names(()), ["source"])

    def test_no_symlink_or_special_file_access(self):
        outside_file = self.outside / "file"
        outside_file.write_bytes(b"keep")
        original = outside_file.stat()
        (self.root / "source").touch()
        (self.root / "folder").mkdir()
        (self.root / "external").symlink_to(self.outside)
        (self.root / "link").symlink_to(outside_file)
        (self.root / "internal").symlink_to("source")
        (self.root / "broken").symlink_to("missing")
        os.mkfifo(self.root / "fifo")
        self.assertCountEqual(self.store.names(()), ["source", "folder"])
        for path in [("external",), ("external", "file"), ("link",), ("internal",),
                     ("broken",), ("fifo",)]:
            with self.subTest(path=path), self.assertRaises(FileNotFoundError):
                self.store.stat(path)
            for func, *args in [(self.store.names, path), *self.mutations_and_open(path)]:
                with self.subTest(path=path, func=func.__name__), self.assertRaises(OSError):
                    func(*args)
        for func, *args in self.mutations_and_open(("external", "new")):
            with self.subTest(func=func.__name__), self.assertRaises(OSError):
                func(*args)
        self.assertEqual(list(self.outside.iterdir()), [outside_file])
        self.assertEqual(outside_file.stat().st_mode, original.st_mode)
        self.assertEqual(outside_file.stat().st_mtime_ns, original.st_mtime_ns)
        self.assertEqual(outside_file.read_bytes(), b"keep")
        self.assertCountEqual(self.store.names(()), ["source", "folder"])

    def test_parent_symlink_swap_cannot_redirect_unlink(self):
        parent = self.root / "parent"
        parent.mkdir()
        (parent / "file").touch()
        (self.outside / "file").write_bytes(b"keep")
        unlink = os.unlink

        def swap_parent(name, *, dir_fd):
            parent.rename(self.root / "moved")
            parent.symlink_to(self.outside)
            return unlink(name, dir_fd=dir_fd)

        with patch.object(os, "unlink", side_effect=swap_parent):
            self.store.unlink(("parent", "file"))
        self.assertFalse((self.root / "moved" / "file").exists())
        self.assertEqual((self.outside / "file").read_bytes(), b"keep")

    def test_older_kernel_checks_identity_before_truncate(self):
        path = self.root / "file"
        path.write_bytes(b"original")
        openat = backing._openat

        def legacy(directory, name, flags, mode=0):
            if flags & backing._REGULAR:
                raise OSError(errno.EINVAL, "unsupported flag")
            if not flags & os.O_PATH:
                path.rename(self.root / "moved")
                path.write_bytes(b"replacement")
            return openat(directory, name, flags, mode)

        with patch.object(backing, "_openat", side_effect=legacy):
            with self.assertRaises(OSError) as err:
                self.store.open(("file",), os.O_RDWR | os.O_TRUNC)
        self.assertEqual(err.exception.errno, errno.ESTALE)
        self.assertEqual((self.root / "moved").read_bytes(), b"original")
        self.assertEqual(path.read_bytes(), b"replacement")

    def test_older_libc_and_kernel_can_open_regular_files(self):
        path = self.root / "file"
        path.write_bytes(b"contents")
        syscall = backing._libc.syscall

        class LegacyLibc:
            @staticmethod
            def syscall(number, directory, name, how, size):
                if how[0] & backing._REGULAR:
                    backing.C.set_errno(errno.EINVAL)
                    return -1
                return syscall(number, directory, name, how, size)

        with patch.object(backing, "_libc", LegacyLibc):
            with os.fdopen(self.store.open(("file",), os.O_RDONLY), "rb") as f:
                self.assertEqual(f.read(), b"contents")
            with os.fdopen(self.store.open(("file",), os.O_RDWR | os.O_TRUNC), "r+b") as f:
                self.assertEqual(f.read(), b"")
                f.write(b"updated")
            os.mkfifo(self.root / "fifo")
            with self.assertRaises(FileNotFoundError):
                self.store.open(("fifo",), os.O_RDONLY)
        self.assertEqual(path.read_bytes(), b"updated")

    def test_mount_boundary_is_requested_and_exdev_is_hidden(self):
        (self.root / "nested").mkdir()
        (self.root / "ordinary").touch()
        openat = backing._openat
        self.assertEqual(backing._RESOLVE & 0x0d, 0x0d)

        def block_mount(directory, name, flags, mode=0):
            if name.split(b"/")[0] == b"nested":
                raise OSError(errno.EXDEV, "cross-mount lookup")
            return openat(directory, name, flags, mode)

        with patch.object(backing, "_openat", side_effect=block_mount):
            self.assertEqual(self.store.names(()), ["ordinary"])
            with self.assertRaises(FileNotFoundError):
                self.store.stat(("nested",))
            with self.assertRaises(OSError) as err:
                self.store.create(("nested", "file"), 0o600)
            self.assertEqual(err.exception.errno, errno.EXDEV)


if __name__ == "__main__":
    unittest.main()
