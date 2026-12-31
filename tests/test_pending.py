# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Ambiguous create responses and intervening saves on a synthetic Drive."""
from contextlib import closing
import unittest
from unittest.mock import patch

from drivedrop import changes, runtime as rt, sync
from drivedrop.drive import DriveError
from tests import test_layout as layout


class PendingTests(unittest.TestCase):
    setUp = layout.LayoutTest.setUp
    desktop = layout.LayoutTest.desktop
    direct = layout.LayoutTest.direct
    step = layout.LayoutTest.step
    upgrade = layout.LayoutTest.upgrade
    child = layout.LayoutTest.child
    create = layout.LayoutTest.create
    read = layout.LayoutTest.read
    write = layout.LayoutTest.write

    def lose_reply(self, method="upload_to"):
        original = getattr(self.drive, method)

        def lost(*args, **kwargs):
            if method == "upload_to":
                self.assertIsNotNone(kwargs.get("ident"))
            original(*args, **kwargs)
            raise DriveError("Simulated lost response")

        with patch.object(self.drive, method, side_effect=lost):
            self.step("Retrying")

    def draft(self, path, parent):
        self.create(path, b"draft")
        self.lose_reply()
        ident = self.child(parent, "file.txt")
        self.write(b"final", path)
        self.assertEqual(self.drive.data, {ident: b"draft"})
        return ident

    def check_recovery(self, path, parent):
        self.direct()
        with self.desktop():
            ident = self.draft(path, parent)
        with self.desktop():
            self.assertEqual(self.read(path), b"final")
            self.step()
            self.step()
            self.assertEqual(self.child(parent, "file.txt"), ident)
            self.assertEqual(self.drive.data, {ident: b"final"})
            self.assertEqual(self.drive.create_count, 1)
            self.assertEqual(self.drive.updates, [ident])
            with closing(sync.Journal(rt.journal_path(self.cfg))) as db:
                self.assertIsNotNone(db.linked(ident))
                for table in ("reservations", "pending_uploads", "scratch"):
                    self.assertFalse(db.db.execute(f"SELECT 1 FROM {table}").fetchall())
        with self.desktop():
            self.write(b"published", path)
            self.step()
            self.assertEqual(self.drive.data, {ident: b"published"})

    def test_my_drive_lost_reply_and_new_save_reuse_single_id(self):
        self.check_recovery("/file.txt", self.drive.primary)

    def test_virtual_lost_reply_and_new_save_reuse_single_id(self):
        online = self.drive.create_folder(self.drive.primary, "Online")["id"]
        self.check_recovery("/Online/file.txt", online)

    def test_repeated_lost_replies_and_more_edits(self):
        self.direct()
        with self.desktop():
            ident = self.draft("/file.txt", self.drive.primary)
            self.lose_reply("update")
            self.assertEqual(self.drive.data, {ident: b"final"})
            self.write(b"third", "/file.txt")
        with self.desktop():
            self.step()
            self.assertEqual(self.drive.data, {ident: b"third"})
            self.assertEqual(self.drive.updates, [ident, ident])

    def test_interruption_before_first_byte_and_new_save_reuses_reserved_id(self):
        self.direct()
        with self.desktop():
            self.create("/file.txt", b"first")
            with patch.object(self.drive, "upload_to", side_effect=DriveError("Offline")):
                self.step("Retrying")
            ident = self.drive.reserved[-1]
            self.write(b"latest", "/file.txt")
        with self.desktop():
            self.step()
            self.assertEqual(self.drive.data, {ident: b"latest"})
            self.assertEqual(self.drive.updates, [])

    def test_different_remote_edit_leaves_both_versions_intact(self):
        self.direct()
        with self.desktop():
            ident = self.draft("/file.txt", self.drive.primary)
            self.drive.edit(ident, b"remote")
            self.step("Retrying")
            self.assertEqual(self.read("/file.txt"), b"final")
            self.assertEqual(self.drive.data, {ident: b"remote"})
            self.assertEqual(self.drive.updates, [])

    def test_stale_folder_listing_uses_the_reserved_id(self):
        self.direct()
        with self.desktop():
            ident = self.draft("/file.txt", self.drive.primary)
            with patch.object(self.drive, "named_children", return_value=[]), \
                    patch.object(self.drive, "upload_to", side_effect=AssertionError("second create")):
                self.step()
            self.assertEqual(self.drive.data, {ident: b"final"})

    def test_permission_change_keeps_local_edits_without_writing(self):
        self.direct()
        with self.desktop():
            ident = self.draft("/file.txt", self.drive.primary)
            self.drive.meta[ident]["capabilities"]["canModifyContent"] = False
            self.step("Retrying")
            self.assertEqual(self.drive.data, {ident: b"draft"})
            self.assertEqual(self.read("/file.txt"), b"final")
            self.assertEqual(self.drive.updates, [])

    def test_different_sibling_with_the_same_name_and_bytes_is_not_adopted(self):
        self.direct()
        with self.desktop():
            ident = self.draft("/file.txt", self.drive.primary)
            self.drive.relocate(self.drive.info(ident), "moved.txt")
            other = self.drive.put("file.txt", b"final", self.drive.primary)
            self.step("Retrying")
            with closing(sync.Journal(rt.journal_path(self.cfg))) as db:
                self.assertIsNone(db.bound("file.txt"))
            self.assertEqual(self.drive.data, {ident: b"draft", other: b"final"})
            self.assertEqual(self.drive.updates, [])

    def test_mounted_moves_and_trash_wait_for_pending_file(self):
        self.direct()
        with self.desktop():
            self.fs("mkdir", "/Here", 0o700)
            parent = self.child(self.drive.primary, "Here")
            ident = self.draft("/Here/file.txt", parent)
            with self.assertRaises(OSError):
                self.fs("rename", "/Here/file.txt", "/later.txt")
            with self.assertRaises(OSError):
                self.fs("unlink", "/Here/file.txt")
            with self.assertRaises(OSError):
                self.fs("rename", "/Here", "/There")
            self.step()
            self.assertEqual(self.drive.data, {ident: b"final"})

    def test_remote_parent_move_holds_pending_bytes_in_place(self):
        self.direct()
        with self.desktop():
            self.fs("mkdir", "/Here", 0o700)
            parent = self.child(self.drive.primary, "Here")
            ident = self.draft("/Here/file.txt", parent)
            self.drive.relocate_folder(self.drive.info(parent), "Elsewhere")
            self.step("Retrying")
            self.assertEqual(self.read("/Here/file.txt"), b"final")
            self.assertEqual(self.drive.data, {ident: b"draft"})
            self.drive.relocate_folder(self.drive.info(parent), "Here")
            self.step()
            self.assertEqual(self.drive.data, {ident: b"final"})

    def test_unrelated_local_replacement_cannot_inherit_attempt(self):
        self.direct()
        with self.desktop():
            ident = self.draft("/file.txt", self.drive.primary)
            temp = rt.FOLDER / ".other"
            temp.write_bytes(b"unrelated")
            temp.replace(rt.FOLDER / "file.txt")
            self.step("Retrying")
            self.assertEqual(self.drive.data, {ident: b"draft"})
            self.assertEqual(self.read("/file.txt"), b"unrelated")

    def test_virtual_cache_transition_interrupted_before_layout_upgrade(self):
        online = self.drive.create_folder(self.drive.primary, "Online")["id"]
        with self.desktop():
            self.create("/local.txt", b"pre-upgrade")
            self.create("/Online/file.txt", b"queued")
            with patch.object(changes, "plan", side_effect=DriveError("interrupted")):
                self.step("Retrying")
            ident = self.child(online, "file.txt")
            self.upgrade()
        with self.desktop():
            self.step()
            self.assertEqual(self.read("/Online/file.txt"), b"queued")
            self.assertEqual(self.drive.data[ident], b"queued")
            self.assertEqual(self.drive.create_count, 2)
