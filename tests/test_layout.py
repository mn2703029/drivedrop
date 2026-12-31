# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""My Drive layout and pre-mount upgrades. No account, live Drive or desktop."""
from contextlib import closing
from copy import deepcopy
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from drivedrop import layout, runtime as rt, sync
from drivedrop.backing import Backing
from drivedrop.drive import FOLDER, ItemError, RevisionConflict
from tests import test_folders as folders


class MyDrive(folders.FolderDrive):
    primary = "real-root-id"

    def __init__(self):
        super().__init__()
        self.meta[self.root]["parents"] = [self.primary]
        self.meta[self.primary] = dict(id=self.primary, name="My Drive", parents=[], mimeType=FOLDER,
            version="1", trashed=False, capabilities={"canAddChildren": True}, appProperties={})
        self.root_checks = 0

    def root_id(self):
        return self.primary

    def info(self, ident):
        return super().info(self.primary if ident == "root" and self.primary in self.meta else ident)

    def browse(self, parent, drive_id=None):
        return super().browse(self.primary if parent == "root" else parent, drive_id)

    def named_children(self, parent, name):
        return [i for i in self.browse(parent["id"]) if i["name"] == name]

    def root_snapshot(self, ident):
        self.root_checks += 1
        if ident != self.primary:
            raise ItemError("Wrong My Drive ID")
        return [self.info(i) for i, item in self.meta.items()
                if not item["trashed"] and item.get("appProperties", {}).get("drivedrop")]

    def relocate_folder(self, item, name, parent=None, *, allow_legacy_folder=False):
        if item["id"] == self.root:
            assert allow_legacy_folder
            return folders.files.MovableDrive.relocate(self, item, name, parent)
        if parent == self.primary:
            self._folder(item)
            return folders.files.MovableDrive.relocate(self, item, name, parent)
        return super().relocate_folder(item, name, parent)

    def trash_folder(self, item, *, allow_legacy_folder=False):
        if item["id"] == self.root:
            assert allow_legacy_folder
            return folders.files.MovableDrive.trash(self, item)
        return super().trash_folder(item)


class LayoutTest(unittest.TestCase):
    desktop = folders.FolderTests.desktop
    read = folders.FolderTests.read
    write = folders.FolderTests.write
    step = folders.FolderTests.step
    child = folders.FolderTests.child
    create = folders.FolderTests.create
    tree = folders.FolderTests.tree
    trash = folders.FolderTests.trash

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.drive = MyDrive()
        self.cfg = dict(client_id=rt.cloud.CLIENT, key="account", root_id=self.drive.root,
                        user_id="user", paused=False)
        self.enterContext(patch.object(sync, "SETTLE", 0))
        self.enterContext(patch.object(rt, "open_session", return_value=self.drive))

    def upgrade(self):
        with closing(sync.Journal(rt.journal_path(self.cfg))) as db:
            self.cfg = layout.upgrade(self.cfg, db, self.drive, self.fd)
        self.assertEqual(self.cfg, rt.read(rt.CONFIG))
        self.assertTrue(rt.my_drive(self.cfg))

    def direct(self):
        self.cfg.update(root_id=self.drive.primary, layout="my-drive")

    def test_new_document_renames_on_first_attempt_after_metadata_changes(self):
        self.direct()
        with self.desktop():
            self.create("/Untitled Document", b"")
            self.step()
            ident = self.child(self.drive.primary, "Untitled Document")
            old = rt.FOLDER / "Untitled Document"
            os.utime(old, ns=(1000000000, 2000000000))
            relocate = self.drive.relocate

            def finish_metadata(*args):
                saved = relocate(*args)
                os.chmod(old, 0o640)
                return saved

            with patch.object(self.drive, "relocate", side_effect=finish_metadata):
                self.fs("rename", "/Untitled Document", "/TEST DOCUMENT")
            self.step()
            self.assertFalse(old.exists())
            self.assertEqual((rt.FOLDER / "TEST DOCUMENT").read_bytes(), b"")
            self.assertEqual(self.child(self.drive.primary, "TEST DOCUMENT"), ident)
            self.assertEqual(self.drive.changes, [ident])
            self.assertEqual(self.drive.create_count, 1)
        with self.desktop("other"):
            self.step()
            self.assertIn("TEST DOCUMENT", self.fs.readdir("/", 0))
            self.assertNotIn("Untitled Document", self.fs.readdir("/", 0))

    def test_metadata_refresh_cannot_authorize_replacement_or_same_size_edit(self):
        self.direct()
        with self.desktop():
            self.create("/original", b"abc")
            self.step()
            ident = self.child(self.drive.primary, "original")
            old = rt.FOLDER / "original"
            old.write_bytes(b"xyz")
            with self.assertRaises(OSError):
                self.fs("rename", "/original", "/renamed")
            self.assertEqual(old.read_bytes(), b"xyz")
            old.rename(rt.FOLDER / "held")
            old.write_bytes(b"abc")
            with self.assertRaises(OSError):
                self.fs("rename", "/original", "/renamed")
            self.assertEqual(self.drive.changes, [])
            self.assertEqual(self.drive.data[ident], b"abc")

    def test_metadata_only_retry_rechecks_the_cloud_destination(self):
        self.direct()
        with self.desktop():
            self.create("/original", b"")
            self.step()
            ident = self.child(self.drive.primary, "original")

            def conflict(*args):
                self.drive.meta[ident]["version"] = "88"
                self.drive.put("taken", b"other file", self.drive.primary)
                raise RevisionConflict("stale")

            with patch.object(self.drive, "relocate", side_effect=conflict) as send:
                with self.assertRaises(FileExistsError):
                    self.fs("rename", "/original", "/taken")
            send.assert_called_once()
            self.assertEqual(self.child(self.drive.primary, "original"), ident)
            self.assertEqual(self.drive.changes, [])

    def test_rename_refreshes_version_once_and_never_retries_a_content_change(self):
        self.direct()
        with self.desktop():
            self.create("/original", b"")
            self.step()
            ident = self.child(self.drive.primary, "original")
            relocate = self.drive.relocate

            def refresh(item, *args):
                if item["version"] != "77":
                    self.drive.meta[ident]["version"] = "77"
                    raise RevisionConflict("stale")
                return relocate(item, *args)

            with patch.object(self.drive, "relocate", side_effect=refresh) as send:
                self.fs("rename", "/original", "/renamed")
            self.assertEqual(send.call_count, 2)
            with patch.object(self.drive, "relocate", side_effect=RevisionConflict("stale")) as send:
                with self.assertRaises(OSError):
                    self.fs("rename", "/renamed", "/other")
            self.assertEqual(send.call_count, 2)

            def edit(*args):
                self.drive.edit(ident, b"other computer")
                raise RevisionConflict("stale")

            with patch.object(self.drive, "relocate", side_effect=edit) as send:
                with self.assertRaises(OSError):
                    self.fs("rename", "/renamed", "/other")
            send.assert_called_once()
            self.assertEqual(self.drive.changes, [ident])
            self.assertEqual(self.drive.data[ident], b"other computer")

    def test_new_full_sign_in_never_creates_a_subfolder(self):
        with self.desktop(), patch.object(rt, "Drive", return_value=self.drive), \
                patch.object(rt, "systemctl"), patch.object(rt.auth, "save"):
            rt.CONFIG.unlink()
            before = deepcopy(self.drive.meta)
            rt.connect({"client_id":rt.cloud.CLIENT, "access_token":"test"}, "user", "test@example.com")
            cfg = rt.read(rt.CONFIG)
            self.assertTrue(rt.my_drive(cfg))
            self.assertEqual(cfg["root_id"], self.drive.primary)
            self.assertEqual(self.drive.meta, before)

    def test_top_level_on_two_machines_has_no_special_upload_folder_or_extra_alias(self):
        self.direct()
        del self.drive.meta[self.drive.root]
        work = self.drive.create_folder("root", "Work")["id"]
        doc = self.drive.put("old.txt", b"present", work)
        with self.desktop():
            self.assertEqual(set(self.fs.readdir("/", 0)) - {".","..","Shared with me","Shared drives"}, {"Work"})
            self.fs("mkdir", "/New", 0o700)
            self.create("/New/inner.txt", b"nested")
            self.create("/new.txt", b"direct")
            self.step()
            self.fs.dirs.clear()
            names = self.fs.readdir("/", 0)
            self.assertEqual(set(names) - {".","..","Shared with me","Shared drives"}, {"Work","New","new.txt"})
            new = self.child(self.drive.primary, "New")
            top = self.child(self.drive.primary, "new.txt")
            nested = self.child(new, "inner.txt")
            self.assertEqual(self.drive.downloads, [])
            self.assertEqual(self.drive.data, {doc:b"present", top:b"direct", nested:b"nested"})
        with self.desktop("other"):
            self.step()
            self.assertIn("new.txt", self.fs.readdir("/", 0))
            self.assertIn("inner.txt", self.fs.readdir("/New", 0))
            self.assertEqual(self.drive.downloads, [])
            self.fs("rename", "/New", "/Trip")
            self.assertEqual(self.read("/Trip/inner.txt"), b"nested")
            self.fs("rename", "/Work/old.txt", "/old.txt")
            self.assertEqual(self.child(self.drive.primary, "old.txt"), doc)
        with self.desktop():
            self.step()
            self.assertTrue((rt.FOLDER / "Trip/inner.txt").is_file())
            self.assertEqual(self.drive.create_count, 2)

    def test_previous_uploads_stay_inside_real_parent_and_earlier_ids_are_reused(self):
        with self.desktop():
            ids = self.tree()
            self.create("/original", b"first")
            self.step()
            origin = self.child(self.drive.root, "original")
            journal = rt.journal_path(self.cfg)
            before = deepcopy(self.drive.meta)
            self.upgrade()
            self.assertEqual(journal, rt.journal_path(self.cfg))
            self.assertEqual(self.drive.meta, before)
            self.assertEqual(self.drive.changes, [])
        with self.desktop():
            self.step()
            self.step()
            self.assertEqual(self.drive.meta, before)
            self.assertEqual(self.read("/DriveDrop/Kit/Maps/map.txt"), b"route")
            self.assertNotIn("Kit", self.fs.readdir("/", 0))
            self.assertNotIn("original", self.fs.readdir("/", 0))
            self.assertEqual(self.fs.readdir("/", 0).count("DriveDrop"), 1)
            self.assertEqual(set(self.fs.readdir("/DriveDrop", 0)), {".", "..", "Kit", "original"})
            self.write(b"changed", "/DriveDrop/original")
            self.step()
            self.assertEqual(self.drive.updates, [origin])
            self.fs("rename", "/DriveDrop/Kit", "/Kit")
            self.assertEqual(self.child(self.drive.primary, "Kit"), ids[0])
            self.assertEqual(self.read("/Kit/Maps/map.txt"), b"route")
            self.fs("rename", "/DriveDrop/original", "/original")
            self.assertEqual(self.child(self.drive.primary, "original"), origin)
            self.trash("/DriveDrop")
            self.step()
            self.assertTrue(self.drive.info(self.drive.root)["trashed"])
            self.assertEqual(self.drive.create_count, 3)

    def test_pending_upload_uses_earlier_parent_new_upload_goes_to_my_drive(self):
        with self.desktop():
            self.create("/pending.txt", b"pending")
            (rt.FOLDER / ".hidden").write_bytes(b"ignore")
            with closing(rt.Worker(self.cfg, SimpleNamespace(fd=self.fd, check=lambda: None),
                                   upgrade=True)) as worker:
                worker.step()
                self.assertEqual(worker.status["phase"], "Ready", worker.status)
                self.cfg = worker.cfg
            self.assertTrue(rt.my_drive(self.cfg))
            self.child(self.drive.root, "pending.txt")
            self.assertTrue((rt.FOLDER / ".hidden").exists())
        with self.desktop():
            self.create("/new.txt", b"new")
            self.step()
            self.child(self.drive.primary, "new.txt")
            self.assertEqual(self.drive.create_count, 2)

    def test_remote_rename_during_upgrade_follows_same_id_despite_local_ctime_change(self):
        with self.desktop():
            self.create("/old.txt", b"first")
            self.step()
            ident = self.child(self.drive.root, "old.txt")
            self.drive.relocate(self.drive.info(ident), "changed.txt")
            self.upgrade()
        with self.desktop():
            self.step()
            self.step()
            self.assertFalse((rt.FOLDER / "DriveDrop/old.txt").exists())
            self.assertEqual((rt.FOLDER / "DriveDrop/changed.txt").read_bytes(), b"first")
            self.assertEqual(self.drive.data, {ident: b"first"})
            self.assertEqual(self.drive.updates, [])
            self.assertEqual(self.drive.create_count, 1)

    def test_remote_rename_conflicts_with_real_local_edit_during_upgrade(self):
        with self.desktop():
            self.create("/old.txt", b"first")
            self.step()
            ident = self.child(self.drive.root, "old.txt")
            self.drive.relocate(self.drive.info(ident), "changed.txt")
            self.write(b"local edit", "/old.txt")
            self.upgrade()
        with self.desktop():
            self.step("Retrying")
            self.assertEqual((rt.FOLDER / "DriveDrop/old.txt").read_bytes(), b"local edit")
            self.assertEqual(self.drive.data, {ident: b"first"})
            self.assertEqual(self.drive.updates, [])

    def test_pre_upgrade_remote_trash_preserves_the_unedited_local_copy(self):
        with self.desktop():
            self.create("/old.txt", b"first")
            self.step()
            ident = self.child(self.drive.root, "old.txt")
            self.drive.trash(self.drive.info(ident))
            self.upgrade()
        with self.desktop():
            self.step()
            self.step()
            self.assertFalse((rt.FOLDER / "DriveDrop/old.txt").exists())
            self.assertEqual((self.cache / "Removed/old.txt").read_bytes(), b"first")
            self.assertEqual(self.drive.updates, [])
            self.assertEqual(self.drive.create_count, 1)

    def test_unrelated_replacement_before_upgrade_stops_without_publishing(self):
        with self.desktop():
            self.create("/shared.txt", b"intended for collaborators")
            self.step()
            ident = self.child(self.drive.root, "shared.txt")
            path = rt.FOLDER / "shared.txt"
        private = self.base / "private"
        private.write_bytes(b"unpublished")
        private.replace(path)
        with self.desktop():
            with self.assertRaisesRegex(sync.SyncError, "shared.txt” was replaced"):
                self.upgrade()
            self.assertEqual(path.read_bytes(), b"unpublished")
            self.assertEqual(rt.read(rt.CONFIG), self.cfg)
            self.assertEqual(self.drive.data, {ident: b"intended for collaborators"})
            path.rename(private)
            self.upgrade()
        with self.desktop():
            self.step()
            self.assertEqual(private.read_bytes(), b"unpublished")
            self.assertEqual(self.drive.data, {ident: b"intended for collaborators"})
            self.assertEqual(self.drive.updates, [])

    def test_interrupted_upgrade_rechecks_replaced_child_inside_staged_directory(self):
        with self.desktop():
            ids = self.tree()
            rename = Backing.rename

            def interrupted(local, source, destination):
                rename(local, source, destination)
                raise OSError("interrupted")

            with patch.object(Backing, "rename", interrupted), self.assertRaises(OSError):
                self.upgrade()
            stage, = rt.FOLDER.glob(".drivedrop-layout-*")
            incoming = self.base / "other"
            incoming.write_bytes(b"private")
            incoming.replace(stage / "Kit/Maps/map.txt")
        with self.desktop():
            with self.assertRaisesRegex(sync.SyncError, "Kit/Maps/map.txt"):
                self.upgrade()
            self.assertEqual(self.drive.data[ids[-1]], b"route")
            self.assertEqual((stage / "Kit/Maps/map.txt").read_bytes(), b"private")
            self.assertEqual(self.drive.updates, [])

    def test_replacement_with_identical_bytes_and_later_atomic_save_keep_original_id(self):
        with self.desktop():
            self.create("/same.txt", b"first")
            self.step()
            ident = self.child(self.drive.root, "same.txt")
            path = rt.FOLDER / "same.txt"
        replacement = self.base / "replacement"
        replacement.write_bytes(b"first")
        replacement.replace(path)
        with self.desktop():
            self.upgrade()
        with self.desktop():
            self.step()
            self.assertEqual(self.drive.updates, [])
            self.create("/DriveDrop/.goutputstream-TEST", b"saved")
            self.fs("rename", "/DriveDrop/.goutputstream-TEST", "/DriveDrop/same.txt")
            self.step()
            self.assertEqual(self.drive.updates, [ident])
            self.assertEqual(self.drive.data, {ident: b"saved"})

    def test_empty_upgrade_creates_no_folder_and_needs_no_old_parent(self):
        del self.drive.meta[self.drive.root]
        with self.desktop():
            self.upgrade()
            self.assertEqual(list(rt.FOLDER.iterdir()), [])
            self.assertEqual(len(self.drive.meta), 1)

    def test_previous_folder_missing_or_moved_with_local_files_stops_safely(self):
        for parent in ("elsewhere", self.drive.primary):
            with self.desktop():
                path = rt.FOLDER / "important.txt"
                path.write_bytes(b"keep")
                self.drive.meta[self.drive.root].update(parents=[parent],trashed=parent==self.drive.primary)
                with self.assertRaises(sync.SyncError):
                    self.upgrade()
                self.assertEqual(rt.read(rt.CONFIG), self.cfg)
                self.assertEqual(path.read_bytes(), b"keep")
                self.assertEqual(self.drive.data, {})

    def test_upgrade_recovers_after_partial_rename_even_with_overlapping_names(self):
        with self.desktop():
            self.create("/sample.txt", b"top")
            (rt.FOLDER / "DriveDrop").mkdir()
            self.create("/DriveDrop/sample.txt", b"nested")
            self.step()
            before = deepcopy(self.drive.meta)
            original = Backing.rename
            def interrupt(local, src, dst):
                original(local, src, dst)
                raise OSError("power failure")
            with patch.object(Backing, "rename", interrupt), self.assertRaises(OSError):
                self.upgrade()
            self.assertFalse(rt.my_drive(rt.read(rt.CONFIG)))
        with self.desktop():
            self.upgrade()
        with self.desktop():
            self.step()
            self.assertEqual(self.read("/DriveDrop/sample.txt"), b"top")
            self.assertEqual(self.read("/DriveDrop/DriveDrop/sample.txt"), b"nested")
            self.assertEqual(self.drive.meta, before)
            self.assertEqual(self.drive.create_count, 2)

    def test_upgrade_after_interruption_writing_config_does_not_nest_twice(self):
        with self.desktop():
            self.create("/sample.txt", b"top")
            self.step()
            with patch.object(rt,"write",side_effect=OSError("interrupted")), self.assertRaises(OSError):
                self.upgrade()
        with self.desktop():
            self.upgrade()
            self.assertEqual((rt.FOLDER / "DriveDrop/sample.txt").read_bytes(), b"top")
            self.assertEqual(self.drive.create_count, 1)

    def test_untagged_root_name_collision_cannot_replace_or_duplicate(self):
        self.direct()
        with self.desktop():
            self.create("/work.txt", b"local")
            cloud = self.drive.put("work.txt", b"remote", self.drive.primary)
            self.step("Retrying")
            self.assertEqual(self.drive.data, {cloud:b"remote"})
            self.assertEqual(self.read("/work.txt"), b"local")
            self.assertEqual(self.drive.create_count, 0)
