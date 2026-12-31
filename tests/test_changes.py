# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""File management across an overlay, an upload folder and a second desktop."""
from contextlib import closing
from copy import deepcopy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from drivedrop import changes, runtime as rt, sync
from drivedrop.drive import DriveError, FOLDER, ItemError
from tests import test_edits as edits


class MovableDrive(edits.EditableDrive):
    """Drive IDs outlive name changes. Listing results are snapshots, not live objects."""

    def __init__(self):
        super().__init__()
        self.changes = []
        self.downloads = []

    def mkdir(self, parent_id, name):
        ident = super().mkdir(parent_id, name)["id"]
        self.meta[ident].update(version="1", trashed=False, capabilities=dict(
            canEdit=True, canRename=True, canTrash=True, canModifyContent=True,
            canMoveItemWithinDrive=True, canDownload=True, canAddChildren=True))
        return self.info(ident)

    def new_id(self):
        return str(self.sequence + 1)

    def create_folder(self, parent, name, *, tagged=False, ident=None):
        item = self.mkdir(parent if isinstance(parent, str) else parent["id"], name)
        assert ident is None or item["id"] == ident
        if tagged:
            self.meta[item["id"]]["appProperties"] = {"drivedrop": "item"}
        return self.info(item["id"])

    def put(self, *args, **kwargs):
        ident = super().put(*args, **kwargs)
        self.meta[ident]["capabilities"].update(
            canRename=True, canTrash=True, canMoveItemWithinDrive=True)
        return ident

    def edit(self, ident, data):
        if ident in self.data:
            self.meta[ident]["version"] = str(int(self.meta[ident]["version"]) + 1)
        super().edit(ident, data)

    def download(self, ident, stream):
        self.downloads.append(ident)
        super().download(ident, stream)

    def info(self, ident):
        if ident == "root":
            return dict(id=ident, name="My Drive", mimeType=FOLDER, capabilities=dict(canAddChildren=True))
        return deepcopy(super().info(ident))

    def root_id(self):
        return "root"

    def browse(self, parent, drive_id=None):
        return [self.info(i) for i, item in self.meta.items()
                if parent in item["parents"] and not item["trashed"]]

    def snapshot(self, root_id):
        return [deepcopy(i) for i in super().snapshot(root_id) if not i["trashed"]]

    def _change(self, item, **fields):
        ident = item["id"]
        current = self.meta[ident]
        if current["trashed"] or any(current.get(k) != item.get(k)
                                     for k in ("name", "parents", "version", "md5Checksum")):
            raise ItemError("Stale revision.")
        for field, capability in (("name", "canRename"), ("parents", "canMoveItemWithinDrive"),
                                  ("trashed", "canTrash")):
            if field in fields and fields[field] != current[field] and not current["capabilities"][capability]:
                raise ItemError("Permission denied.")
        current.update(fields, version=str(int(current["version"]) + 1))
        self.changes.append(ident)
        return self.info(ident)

    def relocate(self, item, name, parent=None):
        if parent is None:
            return self._change(item, name=name)
        if not self.info(parent)["capabilities"]["canAddChildren"]:
            raise ItemError("Cannot add a file here.")
        return self._change(item, name=name, parents=[parent])

    def trash(self, item):
        return self._change(item, trashed=True)


class ChangeTests(unittest.TestCase):
    desktop = edits.EditTests.desktop
    read = edits.EditTests.read
    write = edits.EditTests.write
    step = edits.EditTests.step

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.drive = MovableDrive()
        self.key = self.drive.put("note.txt", b"first", "root")
        self.trip = self.drive.mkdir("root", "Trip")["id"]
        self.cfg = dict(client_id=rt.cloud.CLIENT, key="account", root_id=self.drive.root,
                        user_id="user", paused=False)
        self.enterContext(patch.object(sync, "SETTLE", 0))
        self.enterContext(patch.object(rt, "open_session", return_value=self.drive))

    def upload(self):
        (rt.FOLDER / "local.txt").write_bytes(b"local")
        self.step()
        ident, = self.drive.data.keys() - {self.key}
        return ident

    def assert_location(self, ident, name, parent):
        item = self.drive.info(ident)
        self.assertFalse(item["trashed"])
        self.assertEqual((item["name"], item["parents"]), (name, [parent]))

    def assert_protected(self):
        with self.assertRaises(OSError):
            self.fs("rename", "/note.txt", "/other.txt")
        with self.assertRaises(OSError):
            self.fs("unlink", "/note.txt")
        self.assertEqual(self.drive.changes, [])
        self.assert_location(self.key, "note.txt", "root")

    def test_cloud_only_file_can_move_between_folders_and_root_without_download(self):
        archive = self.drive.mkdir("root", "Archive")["id"]
        with self.desktop():
            source = "/note.txt"
            for destination, parent in (("/plan.txt", "root"), ("/Trip/plan.txt", self.trip),
                                        ("/Archive/plan.txt", archive), ("/final.txt", "root")):
                self.fs("rename", source, destination)
                self.assert_location(self.key, Path(destination).name, parent)
                self.assertNotIn(Path(source).name, self.fs.readdir(str(Path(source).parent), 0))
                self.assertIn(Path(destination).name, self.fs.readdir(str(Path(destination).parent), 0))
                source = destination
            self.fs("unlink", source)
            self.assertNotIn("final.txt", self.fs.readdir("/", 0))
            self.step()
            self.assertTrue(self.drive.meta[self.key]["trashed"])
            self.assertEqual(self.drive.data[self.key], b"first")
            self.assertEqual(self.drive.downloads, [])
            self.assertEqual(self.drive.create_count, 0)

    def test_downloaded_trash_preserves_bytes_without_replacing_previous_recovery(self):
        with self.desktop():
            self.read()
            self.fs("rename", "/note.txt", "/Trip/plan.txt")
            self.assertEqual(self.read("/Trip/plan.txt"), b"first")
            removed = self.cache / "Removed"
            removed.mkdir(exist_ok=True)
            previous = removed / "plan.txt"
            previous.write_bytes(b"older")
            self.fs("unlink", "/Trip/plan.txt")
            self.step()
            self.assertTrue(self.drive.meta[self.key]["trashed"])
            self.assertEqual(previous.read_bytes(), b"older")
            self.assertCountEqual([p.read_bytes() for p in removed.iterdir()], [b"older", b"first"])
            self.assertEqual(list(self.cache.iterdir()), [removed])
            with closing(sync.Journal(rt.journal_path(self.cfg))) as db:
                self.assertIsNone(db.linked(self.key))
                self.assertIsNone(db.position(self.key))

    def test_upload_rename_then_local_and_virtual_move_retains_one_drive_id(self):
        with self.desktop():
            ident = self.upload()
            self.fs("rename", "/local.txt", "/new.txt")
            self.assert_location(ident, "new.txt", self.drive.root)
            self.step()
            (rt.FOLDER / "Work").mkdir()
            self.fs("rename", "/new.txt", "/Work/new.txt")
            self.step()
            work, = [i for i in self.drive.browse(self.drive.root) if i["name"] == "Work"]
            self.assert_location(ident, "new.txt", work["id"])
            self.assertEqual((rt.FOLDER / "Work/new.txt").read_bytes(), b"local")
            self.fs("rename", "/Work/new.txt", "/Trip/new.txt")
            self.assert_location(ident, "new.txt", self.trip)
            self.step()
            self.step()
            self.assertFalse((rt.FOLDER / "Work/new.txt").exists())
            self.assertEqual(self.read("/Trip/new.txt"), b"local")
            self.assertEqual(self.drive.create_count, 1)
            self.assertEqual(self.drive.updates, [])
            self.assertEqual(self.drive.changes, [ident] * 3)

    def test_second_desktop_renames_moves_and_trashes_first_desktops_upload(self):
        with self.desktop("a"):
            ident = self.upload()
        with self.desktop("b"):
            self.assertEqual(self.read("/DriveDrop/local.txt"), b"local")
            self.fs("rename", "/DriveDrop/local.txt", "/DriveDrop/renamed.txt")
        with self.desktop("a"):
            self.step()
            self.assertFalse((rt.FOLDER / "local.txt").exists())
            self.assertEqual((rt.FOLDER / "renamed.txt").read_bytes(), b"local")
        with self.desktop("b"):
            self.fs("rename", "/DriveDrop/renamed.txt", "/Trip/renamed.txt")
        with self.desktop("a"):
            self.step()
            self.assertFalse((rt.FOLDER / "renamed.txt").exists())
            self.assertEqual(self.read("/Trip/renamed.txt"), b"local")
        with self.desktop("b"):
            self.fs("unlink", "/Trip/renamed.txt")
        with self.desktop("a"):
            self.step()
            self.step()
            self.assertNotIn("renamed.txt", self.fs.readdir("/Trip", 0))
            self.assertEqual((self.cache / "Removed/renamed.txt").read_bytes(), b"local")
        self.assertTrue(self.drive.meta[ident]["trashed"])
        self.assertEqual(self.drive.create_count, 1)
        self.assertEqual(self.drive.changes, [ident] * 3)

    def test_downloaded_copy_follows_remote_rename_move_and_trash(self):
        with self.desktop("b"):
            self.read()
        with self.desktop("a"):
            self.fs("rename", "/note.txt", "/new.txt")
        with self.desktop("b"):
            self.step()
            self.assertFalse(self.copy.exists())
            self.assertEqual((self.cache / "new.txt").read_bytes(), b"first")
        with self.desktop("a"):
            self.fs("rename", "/new.txt", "/Trip/new.txt")
        with self.desktop("b"):
            self.step()
            self.assertEqual(self.read("/Trip/new.txt"), b"first")
        with self.desktop("a"):
            self.fs("unlink", "/Trip/new.txt")
        with self.desktop("b"):
            self.step()
            self.assertEqual((self.cache / "Removed/new.txt").read_bytes(), b"first")
            self.assertFalse((self.cache / "new.txt").exists())
        self.assertEqual(self.drive.downloads, [self.key])

    def test_disabled_grant_paused_and_view_only_files_cannot_change(self):
        with self.desktop():
            rt.write(rt.CONFIG, {**self.cfg, "paused": True})
            self.assert_protected()
        with self.desktop():
            self.drive.meta[self.key]["capabilities"].update(canEdit=False, canRename=False, canTrash=False)
            self.assert_protected()
        self.drive.meta[self.key]["capabilities"].update(canEdit=True, canRename=True, canTrash=True)
        self.cfg.update(client_id="legacy", browse=True, edit=False)
        with self.desktop():
            self.assert_protected()

    def test_rename_cannot_replace_an_existing_cloud_or_local_name(self):
        other = self.drive.put("taken.txt", b"second", self.trip)
        with self.desktop():
            local = rt.FOLDER / "taken.txt"
            local.write_bytes(b"local")
            for destination in ("/Trip/taken.txt", "/taken.txt"):
                with self.assertRaises(OSError):
                    self.fs("rename", "/note.txt", destination)
            self.assert_location(self.key, "note.txt", "root")
            self.assertEqual(self.drive.data[other], b"second")
            self.assertEqual(local.read_bytes(), b"local")
            self.assertEqual(self.drive.changes, [])

    def test_duplicate_alias_renames_only_the_selected_id_and_rechecks_destination(self):
        duplicate = self.drive.put("note.txt", b"second", "root")
        with self.desktop():
            alias, = [name for name in self.fs.readdir("/", 0) if "(Drive " in name]
            self.assertEqual(self.read("/" + alias), b"second")
            # Another desktop claimed this name after Files loaded the directory.
            taken = self.drive.put("taken.txt", b"someone else", "root")
            with self.assertRaises(OSError):
                self.fs("rename", "/" + alias, "/taken.txt")
            self.fs("rename", "/" + alias, "/second.txt")
            self.assertEqual(self.drive.changes, [duplicate])
            self.assert_location(duplicate, "second.txt", "root")
            self.assert_location(self.key, "note.txt", "root")
            self.assertEqual(self.drive.data[taken], b"someone else")

    def test_mount_local_gio_trash_uses_drive_trash_for_uploaded_file(self):
        with self.desktop():
            ident = self.upload()
            directory = rt.FOLDER / f".Trash-{os.getuid()}" / "files"
            directory.mkdir(parents=True)
            self.fs("rename", "/local.txt", f"/{directory.parent.name}/files/local.txt")
            self.step()
            self.assertTrue(self.drive.meta[ident]["trashed"])
            self.assertFalse((rt.FOLDER / "local.txt").exists())
            self.assertEqual((self.cache / "Removed/local.txt").read_bytes(), b"local")
            self.assertEqual(self.drive.create_count, 1)

    def test_worker_recovers_after_server_rename_with_lost_response(self):
        with self.desktop():
            ident = self.upload()
            relocate = self.drive.relocate

            def lost(*args):
                relocate(*args)
                raise DriveError("Lost response")

            with patch.object(self.drive, "relocate", side_effect=lost), self.assertRaises(OSError):
                self.fs("rename", "/local.txt", "/renamed.txt")
            self.assertEqual((rt.FOLDER / "local.txt").read_bytes(), b"local")
        with self.desktop():
            self.step()
            self.step()
            self.assertEqual((rt.FOLDER / "renamed.txt").read_bytes(), b"local")
            self.assertEqual(self.drive.changes, [ident])
            self.assertEqual(self.drive.create_count, 1)

    def test_interrupted_local_rename_is_recovered_before_scanning_for_uploads(self):
        with self.desktop():
            ident = self.upload()
            with patch.object(changes, "_finish", side_effect=OSError("interrupted")), self.assertRaises(OSError):
                self.fs("rename", "/local.txt", "/renamed.txt")
            self.assertEqual((rt.FOLDER / "renamed.txt").read_bytes(), b"local")
        with self.desktop():
            self.step()
            self.step()
            with closing(sync.Journal(rt.journal_path(self.cfg))) as db:
                self.assertEqual(db.linked(ident)[0], "renamed.txt")
                self.assertIsNone(db.local("local.txt"))
            self.assertEqual(self.drive.create_count, 1)
            self.assertEqual(self.drive.changes, [ident])

    def test_removed_backing_file_alone_never_requests_trash(self):
        with self.desktop():
            ident = self.upload()
            (rt.FOLDER / "local.txt").unlink()
            self.step()
            self.assert_location(ident, "local.txt", self.drive.root)
            self.assertEqual(self.drive.changes, [])

    def test_open_writer_and_dirty_copy_are_protected(self):
        with self.desktop():
            handle = self.fs.open("/note.txt", os.O_RDWR)
            try:
                self.assert_protected()
            finally:
                self.fs.release("/note.txt", handle)
            self.write(b"pending")
            self.assert_protected()
            self.assertEqual(self.copy.read_bytes(), b"pending")
            self.step()
            self.assertEqual(self.drive.data[self.key], b"pending")

    def test_stale_download_cannot_rename_or_trash_a_new_remote_revision(self):
        with self.desktop():
            self.read()
            self.drive.edit(self.key, b"new remote revision")
            self.assert_protected()
            self.assertEqual(self.copy.read_bytes(), b"first")
            self.assertEqual(self.drive.data[self.key], b"new remote revision")

    def test_incoming_trash_cannot_remove_an_unsynced_edit(self):
        with self.desktop():
            self.write(b"unsent")
            self.drive.trash(self.drive.info(self.key))
            self.step("Retrying")
            self.assertEqual(self.copy.read_bytes(), b"unsent")
            self.assertEqual(self.drive.data[self.key], b"first")
            self.assertEqual(self.drive.updates, [])
            self.assertEqual(self.drive.create_count, 0)

    def test_duplicate_cannot_inherit_previous_selection_on_cache_expiry(self):
        other = self.drive.put("note.txt", b"other", "root")
        with self.desktop():
            self.fs.readdir("/", 0)
            self.drive.trash(self.drive.info(self.key))
            self.fs.dirs.clear()
            with self.assertRaises(OSError):
                self.fs("unlink", "/note.txt")
            self.assert_location(other, "note.txt", "root")
            self.fs.readdir("/", 0)
            self.fs("unlink", "/note.txt")
            self.assertTrue(self.drive.meta[other]["trashed"])

    def test_stale_snapshot_cannot_reclaim_a_new_copy_after_trash(self):
        with self.desktop():
            ident = self.upload()
            previous = self.drive.snapshot(self.drive.root)
            self.fs("unlink", "/local.txt")
            path = rt.FOLDER / "local.txt"
            path.write_bytes(b"local")
            with patch.object(self.drive, "snapshot", return_value=previous):
                self.step("Retrying")
                self.assertTrue(path.is_file())
            self.step()
            self.assertTrue(self.drive.meta[ident]["trashed"])
            self.assertEqual(path.read_bytes(), b"local")
            self.assertEqual(self.drive.create_count, 2)

    def test_new_local_subfolder_can_receive_an_online_only_file(self):
        with self.desktop():
            self.fs.mkdir("/Personal", 0o700)
            self.fs("rename", "/note.txt", "/Personal/note.txt")
            self.assertIn("note.txt", self.fs.readdir("/Personal", 0))
            self.assertEqual(self.drive.downloads, [])
            self.step()
            self.assertEqual(self.read("/Personal/note.txt"), b"first")
            self.fs("rename", "/Personal/note.txt", "/Trip/again.txt")
            self.assert_location(self.key, "again.txt", self.trip)
            self.assertEqual(self.drive.create_count, 0)

    def test_no_fallback_to_an_untagged_or_ambiguous_folder(self):
        with self.desktop():
            # An unlinked folder that predates the mount, alongside a
            # same-name Drive folder that the app did not create.
            (rt.FOLDER / "Personal").mkdir()
            self.drive.mkdir(self.drive.root, "Personal")
            with self.assertRaises(OSError):
                self.fs("rename", "/note.txt", "/Personal/note.txt")
            self.drive.mkdir(self.drive.root, "Personal")
            (rt.FOLDER / "Personal/test.txt").write_bytes(b"new")
            self.step("Retrying")
            self.assertEqual(self.drive.changes, [])
            self.assertEqual(self.drive.create_count, 0)

    def test_simulated_outage_and_account_change_leave_local_file_intact(self):
        with self.desktop():
            ident = self.upload()
            with patch.object(self.drive, "trash", side_effect=DriveError("Offline")):
                with self.assertRaises(OSError):
                    self.fs("unlink", "/local.txt")
            rt.write(rt.CONFIG, {**self.cfg, "key": "different-login"})
            with self.assertRaises(OSError):
                self.fs("rename", "/local.txt", "/unwanted.txt")
            self.assertEqual((rt.FOLDER / "local.txt").read_bytes(), b"local")
            self.assert_location(ident, "local.txt", self.drive.root)
            self.assertEqual(self.drive.changes, [])
