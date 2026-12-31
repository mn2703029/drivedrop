# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check the local Files entry, with isolated XDG directories for MIME registration."""
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from drivedrop import marker


class MarkerTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.base / "DriveDrop"
        self.folder.mkdir()
        self.path = self.folder / marker.NAME

    def test_create_no_execute_permission_reuse_and_remove(self):
        self.assertFalse(marker.is_marker(self.folder))
        self.assertTrue(marker.ensure(self.folder))
        self.assertTrue(marker.is_marker(self.folder))
        original = self.path.stat()
        self.assertEqual(stat.S_IMODE(original.st_mode), 0o600)
        self.assertTrue(marker.ensure(self.folder))
        self.assertTrue(self.path.samefile(self.folder / "Browse Google Drive"))
        self.assertEqual(self.path.stat().st_ino, original.st_ino)
        self.assertEqual(list(self.folder.iterdir()), [self.path])
        self.assertTrue(marker.remove(self.folder))
        self.assertFalse(marker.remove(self.folder))
        self.assertFalse(self.path.exists())

    def test_user_content_is_never_replaced_or_removed(self):
        self.path.write_bytes(b"notes")
        self.assertFalse(marker.ensure(self.folder))
        self.assertFalse(marker.remove(self.folder))
        self.assertEqual(self.path.read_bytes(), b"notes")
        self.path.unlink()
        self.assertTrue(marker.ensure(self.folder))
        changed = self.path.read_bytes().replace(b"v1", b"v2")
        self.path.write_bytes(changed)
        self.assertFalse(marker.is_marker(self.folder))
        self.assertFalse(marker.ensure(self.folder))
        self.assertFalse(marker.remove(self.folder))
        self.assertEqual(self.path.read_bytes(), changed)

    def test_permissions_and_other_hard_links_preserved(self):
        self.assertTrue(marker.ensure(self.folder))
        self.path.chmod(0o700)
        self.assertFalse(marker.remove(self.folder))
        self.path.chmod(0o600)
        os.link(self.path, self.base / "other")
        self.assertFalse(marker.is_marker(self.folder))
        self.assertFalse(marker.remove(self.folder))
        self.assertTrue(self.path.exists())

    def test_ignore_symlinks_special_files_and_directories(self):
        other = self.base / "other"
        other.mkdir()
        self.assertTrue(marker.ensure(other))
        self.path.symlink_to(other / marker.NAME)
        for operation in (marker.ensure, marker.is_marker, marker.remove):
            self.assertFalse(operation(self.folder))
        self.assertTrue(self.path.is_symlink())
        self.assertTrue(marker.is_marker(other))
        self.path.unlink()
        os.mkfifo(self.path)
        self.assertFalse(marker.ensure(self.folder))
        self.assertFalse(marker.remove(self.folder))
        self.assertTrue(self.path.is_fifo())
        self.path.unlink()
        self.path.mkdir()
        self.assertFalse(marker.ensure(self.folder))
        self.assertFalse(marker.remove(self.folder))
        self.assertTrue(self.path.is_dir())

    def test_missing_or_symlinked_root_is_not_created_or_followed(self):
        link = self.base / "redirect"
        self.assertFalse(marker.ensure(link))
        self.assertFalse(link.exists())
        link.symlink_to(self.folder, target_is_directory=True)
        self.assertFalse(marker.ensure(link))
        self.assertTrue(marker.ensure(self.folder))
        self.assertFalse(marker.is_marker(link))
        self.assertFalse(marker.remove(link))
        self.assertTrue(marker.is_marker(self.folder))

    def test_user_file_appearing_during_publication(self):
        link = os.link

        def race(*args, **kwargs):
            self.path.write_bytes(b"my new file")
            return link(*args, **kwargs)

        with patch.object(marker.os, "link", side_effect=race):
            self.assertFalse(marker.ensure(self.folder))
        self.assertEqual(list(self.folder.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), b"my new file")
