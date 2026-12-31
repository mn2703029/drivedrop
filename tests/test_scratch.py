# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Drops and atomic saves inside online folders, with isolated synthetic homes."""
from contextlib import closing
import os
import unittest
from unittest.mock import patch

from drivedrop import changes, runtime as rt, sync
from drivedrop.drive import DriveError
from tests import test_layout as layout, test_pending as pending


class ScratchTests(unittest.TestCase):
    desktop = layout.LayoutTest.desktop
    step = layout.LayoutTest.step
    child = layout.LayoutTest.child
    create = layout.LayoutTest.create
    read = layout.LayoutTest.read
    trash = layout.LayoutTest.trash
    lose_reply = pending.PendingTests.lose_reply

    def setUp(self):
        layout.LayoutTest.setUp(self)
        layout.LayoutTest.direct(self)
        self.work = self.drive.create_folder(self.drive.primary, "Work")["id"]
        self.original = self.drive.put("report", b"original", self.work)

    def test_visible_drops_with_editor_like_names_upload_once_across_remount(self):
        files = {"archive.bak": b"backup", "report.BAK": b"second backup",
                 "report.sqlite": b"database", "report.A1b2C3": b"ordinary"}
        with self.desktop():
            for name, data in files.items():
                self.create("/Work/" + name, data)
        with self.desktop():
            self.step()
            self.step()
            self.assertEqual(self.drive.create_count, len(files))
            self.assertEqual(self.drive.data[self.original], b"original")
            self.assertEqual(list(rt.FOLDER.iterdir()), [])
        with self.desktop("other"):
            for name, data in files.items():
                self.assertEqual(self.read("/Work/" + name), data)

    def test_open_upload_blocks_ancestor_removal_and_waits_for_close(self):
        with self.desktop():
            path = "/Work/report.sqlite"
            key = self.fs("create", path, 0o600)
            try:
                self.fs("write", path, b"part", 0, key)
                self.step("Waiting")
                self.assertEqual(self.drive.create_count, 0)
                self.fs("write", path, b" two", 4, key)
            finally:
                self.fs("release", path, key)
            with self.assertRaises(OSError):
                self.trash("/Work")
            with self.assertRaises(OSError):
                self.fs("rename", "/Work", "/Elsewhere")
            self.step()
            self.assertEqual(self.drive.data[self.child(self.work, "report.sqlite")], b"part two")

    def test_atomic_saves_consume_the_queue_without_publishing_the_temp_file(self):
        with self.desktop():
            for suffix in (".A1b2C3", ".bak", ".tmp"):
                path = "/Work/report" + suffix
                data = suffix.encode()
                self.create(path, data)
                with patch.object(sync, "SETTLE", 60):
                    self.step("Ready" if suffix == ".tmp" else "Waiting")
                self.fs("rename", path, "/Work/report")
                self.step()
                self.assertEqual(self.drive.data, {self.original: data})
                self.assertEqual(self.drive.create_count, 0)
                with closing(sync.Journal(rt.journal_path(self.cfg))) as db:
                    for table in ("scratch", "scratch_pins", "pending_uploads", "reservations"):
                        self.assertFalse(db.db.execute(f"SELECT 1 FROM {table}").fetchall())

    def test_ambiguous_upload_cannot_be_published_over_an_existing_file(self):
        with self.desktop():
            self.create("/Work/report.bak", b"keep")
            self.lose_reply()
            with self.assertRaises(OSError):
                self.fs("rename", "/Work/report.bak", "/Work/report")
            self.step()
            self.assertEqual(self.drive.create_count, 1)
            self.assertEqual(self.drive.data[self.original], b"original")
            self.assertEqual(self.drive.data[self.child(self.work, "report.bak")], b"keep")

    def test_temporary_files_stay_local_until_explicit_rename(self):
        names = (".goutputstream-TEST", "report~", "notes.SWP", "draft.tmp", ".hidden.bak")
        with self.desktop():
            for name in names:
                self.create("/Work/" + name, name.encode())
            self.step()
        with self.desktop():
            self.step()
            self.assertEqual(self.drive.create_count, 0)
            for name in names:
                self.assertEqual(self.read("/Work/" + name), name.encode())
            self.fs("rename", "/Work/.goutputstream-TEST", "/Work/final.bak")
            self.step()
            self.assertEqual(self.drive.create_count, 1)
            self.assertEqual(self.drive.data[self.child(self.work, "final.bak")], names[0].encode())

    def test_download_fragments_and_client_setup_files_do_not_enter_the_queue(self):
        names = ("file.PART", "item.crdownload", "copy.download", "client_secret.json",
                 "client_secret_TEST.apps.googleusercontent.com.json", "CLIENT_SECRET_2.JSON.bak",
                 "DriveDrop-Production.json", "google-desktop.json", "google-desktop.json.bak")
        with self.desktop():
            self.create("/Work/.private", b"private")
            for name in names:
                self.create("/" + name, b"excluded")
                with self.assertRaises(OSError):
                    self.create("/Work/" + name, b"excluded")
                with self.assertRaises(OSError):
                    self.fs("rename", "/Work/.private", "/Work/" + name)
            self.step()
            self.assertEqual(self.read("/Work/.private"), b"private")
            self.assertEqual(self.drive.create_count, 0)

    def test_unrelated_file_cannot_inherit_an_upload_or_an_interrupted_transition(self):
        for scenario in ("new", "lost", "linked"):
            with self.subTest(scenario=scenario), self.desktop(scenario):
                name = scenario + ".bak"
                path = "/Work/" + name
                self.create(path, b"intended")
                if scenario == "lost":
                    self.lose_reply()
                elif scenario == "linked":
                    with patch.object(changes, "plan", side_effect=DriveError("Interrupted")):
                        self.step("Retrying")
                alias = rt.FOLDER / self.fs.scratch[("Work", name)][0]
                saved = self.base / "saved"
                alias.rename(saved)
                alias.write_bytes(b"unrelated")
                self.step("Retrying")
                self.assertNotIn(b"unrelated", self.drive.data.values())
                with self.assertRaises(OSError):
                    self.fs("rename", path, "/Work/other")
                saved.replace(alias)
                self.step()
                self.assertEqual(self.drive.data[self.child(self.work, name)], b"intended")
        self.assertEqual(self.drive.create_count, 3)

    def test_mounted_atomic_save_replaces_queued_inode_and_reuses_reserved_id(self):
        with self.desktop():
            self.create("/Work/report.sqlite", b"first")
            self.lose_reply()
            ident = self.child(self.work, "report.sqlite")
            self.create("/Work/.goutputstream-TEST", b"updated")
            self.fs("rename", "/Work/.goutputstream-TEST", "/Work/report.sqlite")
        with self.desktop():
            self.step()
            self.assertEqual(self.drive.data[ident], b"updated")
            self.assertEqual(self.drive.updates, [ident])
            self.assertEqual(self.drive.create_count, 1)

    def strand(self, path, data):
        # Reproduce the previous journal: only path and private alias survived.
        self.create(path, data)
        with closing(sync.Journal(rt.journal_path(self.cfg))) as db:
            alias, = db.db.execute("SELECT alias FROM scratch WHERE path=?", (path,)).fetchone()
            db.db.execute("DELETE FROM pending_uploads WHERE alias=?", (alias,))
            db.db.execute("DELETE FROM scratch_pins WHERE alias=?", (alias,))
        return rt.FOLDER / alias

    def test_legacy_files_are_recovered_locally_even_with_a_replacement_parent(self):
        with self.desktop():
            self.strand("/Work/report.sqlite", b"unpublished")
            self.strand("/Work/file.bak", b"private")
            self.create("/Work/report~", b"temporary")
            with self.assertRaises(OSError):
                self.fs("rename", "/Work", "/Elsewhere")
            with self.assertRaises(OSError):
                self.trash("/Work")
            self.drive.relocate_folder(self.drive.info(self.work), "Moved")
            self.drive.create_folder(self.drive.primary, "Work")
        with self.desktop():
            recovered = self.cache / "Recovered"
            recovered.mkdir(parents=True)
            (recovered / "file.bak").write_bytes(b"old")
            self.step()
            self.step()
            self.assertEqual((recovered / "file.bak").read_bytes(), b"old")
            self.assertEqual((recovered / "report.sqlite").read_bytes(), b"unpublished")
            self.assertCountEqual([p.read_bytes() for p in recovered.iterdir()],
                                  [b"unpublished", b"old", b"private"])
            self.assertNotIn("report.sqlite", self.fs.readdir("/Work", 0))
            self.assertEqual(self.read("/Work/report~"), b"temporary")
            self.assertEqual(self.drive.data, {self.original: b"original"})
            self.assertEqual(len(rt.read(rt.STATUS)["recent"]), 2)
            self.assertIn("Recovered/", rt.read(rt.STATUS)["recent"][0][1])

    def test_missing_parent_and_open_legacy_writer(self):
        with self.desktop():
            path = "/Work/report.bak"
            self.strand(path, b"original")
            handle = self.fs("open", path, os.O_RDWR)
            try:
                self.drive.trash_folder(self.drive.info(self.work))
                self.step("Waiting")
                self.fs("write", path, b" updated", 8, handle)
            finally:
                self.fs("release", path, handle)
            self.step()
            self.assertEqual((self.cache / "Recovered/report.bak").read_bytes(), b"original updated")
            self.assertEqual(self.drive.create_count, 0)

    def test_unsafe_legacy_links_are_neither_moved_nor_sent(self):
        with self.desktop():
            alias = self.strand("/Work/legacy.bak", b"do not upload")
            linked = self.base / "other"
            os.link(alias, linked)
            self.step("Retrying")
            self.assertEqual(alias.read_bytes(), b"do not upload")
            self.assertFalse((self.cache / "Recovered/legacy.bak").exists())
            alias.unlink()
            alias.symlink_to(linked)
            self.step("Retrying")
            self.assertTrue(alias.is_symlink())
            self.assertEqual(linked.read_bytes(), b"do not upload")
            self.assertEqual(self.drive.create_count, 0)
