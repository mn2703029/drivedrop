# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Folder operations across two isolated homes and one in-memory Drive."""
import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from drivedrop import runtime as rt, sync
from drivedrop.drive import DriveError, FOLDER, ItemError
from tests import test_changes as files


class FolderDrive(files.MovableDrive):
    """Model reserved IDs, the app-only snapshot, and inherited folder trash."""

    def __init__(self):
        self.reserved = []
        super().__init__()
        self.meta[self.root]["appProperties"] = {"drivedrop": "root"}

    def new_id(self):
        self.sequence += 1
        ident = f"fake-drive-{self.sequence:08d}"
        self.reserved.append(ident)
        return ident

    def _parent(self, parent):
        expected = parent if isinstance(parent, dict) else None
        item = self.info(expected["id"] if expected else parent)
        if expected and any(expected.get(k) != item.get(k) for k in ("name", "parents", "driveId")):
            raise ItemError("The destination folder changed.")
        if (item["mimeType"] != FOLDER or item.get("trashed")
                or not item["capabilities"].get("canAddChildren")):
            raise ItemError("Cannot add items here.")
        return item["id"]

    def _create(self, parent, name, data, tagged, ident):
        parent = self._parent(parent)
        ident = ident or self.new_id()
        props = {"drivedrop": "item"} if tagged else {}
        if ident in self.meta:
            # A create retry can only confirm the exact operation that already succeeded.
            item = self.info(ident)
            if (item["name"] != name or item["parents"] != [parent] or item["trashed"]
                    or item["appProperties"] != props or self.data.get(ident) != data):
                raise ItemError("Reserved ID already used.")
            return item
        caps = dict(canEdit=True, canRename=True, canTrash=True, canModifyContent=True,
                    canMoveItemWithinDrive=True, canDownload=True, canAddChildren=True,
                    canListChildren=True, canMoveChildrenWithinDrive=True, canTrashChildren=True)
        self.meta[ident] = dict(id=ident, name=name, parents=[parent], mimeType=FOLDER,
                                capabilities=caps, version="1", appProperties=props,
                                trashed=False, explicitlyTrashed=False)
        if data is not None:
            self.edit(ident, data)
        return self.info(ident)

    def create_folder(self, parent, name, *, tagged=False, ident=None):
        return self._create(parent, name, None, tagged, ident)

    def mkdir(self, parent_id, name):
        return self.create_folder(parent_id, name, tagged=True)

    def put(self, name, data, parent=None):
        parent = parent or self.root
        tagged = bool(self.info(parent).get("appProperties", {}).get("drivedrop"))
        return self._create(parent, name, data, tagged, None)["id"]

    def upload_to(self, parent, name, stream, size, *, tagged=False, ident=None):
        data = stream.read()
        assert len(data) == size
        created = ident not in self.meta
        item = self._create(parent, name, data, tagged, ident)
        self.create_count += int(created)
        return item

    def upload(self, parent_id, name, stream, size):
        return self.upload_to(parent_id, name, stream, size, tagged=True)

    def snapshot(self, root_id):
        return [i for i in super().snapshot(root_id)
                if i["appProperties"].get("drivedrop") in ("root", "item")]

    def _folder(self, item):
        if (item["mimeType"] != FOLDER or item["id"] in ("root", self.root, item.get("driveId"))
                or len(item.get("parents", [])) != 1):
            raise ItemError("A real non-root folder is required.")

    def relocate_folder(self, item, name, parent=None):
        self._folder(item)
        if parent is not None:
            parent = self._parent(parent)
            ancestor = parent
            while ancestor != "root":
                if ancestor == item["id"]:
                    raise ItemError("A folder cannot contain itself.")
                ancestor, = self.meta[ancestor]["parents"]
        return super().relocate(item, name, parent)

    def trash_folder(self, item):
        self._folder(item)
        super().trash(item)
        self.meta[item["id"]]["explicitlyTrashed"] = True
        pending = [item["id"]]
        while pending:
            parent = pending.pop()
            for child in self.meta.values():
                if parent in child["parents"]:
                    child["trashed"] = True
                    pending.append(child["id"])
        return self.info(item["id"])

    def relocate(self, item, name, parent=None):
        assert item["mimeType"] != FOLDER
        return super().relocate(item, name, parent)

    def trash(self, item):
        assert item["mimeType"] != FOLDER
        super().trash(item)
        self.meta[item["id"]]["explicitlyTrashed"] = True
        return self.info(item["id"])


class FolderTests(unittest.TestCase):
    desktop = files.ChangeTests.desktop
    read = files.ChangeTests.read
    write = files.ChangeTests.write
    step = files.ChangeTests.step
    assert_location = files.ChangeTests.assert_location

    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.drive = FolderDrive()
        self.archive = self.drive.create_folder("root", "Archive")["id"]
        self.cfg = dict(client_id=rt.cloud.CLIENT, key="account", root_id=self.drive.root,
                        user_id="user", paused=False)
        self.enterContext(patch.object(sync, "SETTLE", 0))
        self.enterContext(patch.object(rt, "open_session", return_value=self.drive))

    def child(self, parent, name):
        matches = [i["id"] for i in self.drive.browse(parent) if i["name"] == name]
        self.assertEqual(len(matches), 1, (parent, name, self.drive.meta))
        return matches[0]

    def create(self, path, data):
        handle = self.fs("create", path, 0o600)
        try:
            self.assertEqual(self.fs("write", path, data, 0, handle), len(data))
        finally:
            self.fs("release", path, handle)

    def trash(self, source):
        directory = f".Trash-{os.getuid()}/files"
        (rt.FOLDER / directory).mkdir(parents=True, exist_ok=True)
        self.fs("rename", source, f"/{directory}/{Path(source).name}")

    def tree(self):
        self.fs("mkdir", "/Kit", 0o700)
        self.fs("mkdir", "/Kit/Maps", 0o700)
        kit = self.child(self.drive.root, "Kit")
        maps = self.child(kit, "Maps")
        self.create("/Kit/list.txt", b"supplies")
        self.create("/Kit/Maps/map.txt", b"route")
        self.step()
        return kit, maps, self.child(kit, "list.txt"), self.child(maps, "map.txt")

    def assert_tree(self, ids, name, parent):
        kit, maps, top, child = ids
        self.assert_location(kit, name, parent)
        self.assert_location(maps, "Maps", kit)
        self.assert_location(top, "list.txt", kit)
        self.assert_location(child, "map.txt", maps)
        self.assertEqual(self.drive.data, {top: b"supplies", child: b"route"})
        self.assertEqual(self.drive.create_count, 2)

    def assert_recovered(self, directory):
        root = self.cache / directory
        files = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
        self.assertEqual(len(files), 2, files)
        top, = [p for p in files if p.name == "list.txt"]
        self.assertEqual(files[top], b"supplies")
        self.assertEqual(files[top.parent / "Maps/map.txt"], b"route")

    def test_empty_and_nested_folders_created_immediately_and_removed_only_when_empty(self):
        with self.desktop():
            self.fs("mkdir", "/Kit", 0o700)
            kit = self.child(self.drive.root, "Kit")
            self.fs("mkdir", "/Kit/Maps", 0o700)
            maps = self.child(kit, "Maps")
            self.assertTrue((rt.FOLDER / "Kit/Maps").is_dir())
            self.assertEqual({i["id"] for i in self.drive.snapshot(self.drive.root)},
                             {self.drive.root, kit, maps})
            self.step()
            with self.assertRaises(OSError) as error:
                self.fs("rmdir", "/Kit")
            self.assertEqual(error.exception.errno, errno.ENOTEMPTY)
            self.fs("rmdir", "/Kit/Maps")
            self.fs("rmdir", "/Kit")
            self.step()
            self.assertTrue(self.drive.info(maps)["explicitlyTrashed"])
            self.assertTrue(self.drive.info(kit)["explicitlyTrashed"])
            self.assertFalse((rt.FOLDER / "Kit").exists())

    def test_direct_upload_to_cloud_folder_and_new_subfolder(self):
        with self.desktop():
            self.fs("mkdir", "/Archive/Box", 0o700)
            box = self.child(self.archive, "Box")
            self.create("/Archive/paper.txt", b"paper")
            self.create("/Archive/Box/label.txt", b"label")
            self.step()
            self.step()
            paper = self.child(self.archive, "paper.txt")
            label = self.child(box, "label.txt")
            self.assertEqual(self.drive.data, {paper: b"paper", label: b"label"})
            self.assertEqual(self.drive.create_count, 2)
            self.assertEqual(self.read("/Archive/Box/label.txt"), b"label")
            self.assertEqual([i["id"] for i in self.drive.snapshot(self.drive.root)], [self.drive.root])
            self.assertFalse((rt.FOLDER / "Archive").exists())

    def test_rename_move_inside_app_and_move_to_cloud_preserve_tree_and_ids(self):
        with self.desktop():
            ids = self.tree()
            self.fs("rename", "/Kit", "/Trip")
            self.assert_tree(ids, "Trip", self.drive.root)
            self.fs("mkdir", "/Storage", 0o700)
            storage = self.child(self.drive.root, "Storage")
            self.fs("rename", "/Trip", "/Storage/Trip")
            self.step()
            self.assert_tree(ids, "Trip", storage)
            self.assertEqual((rt.FOLDER / "Storage/Trip/Maps/map.txt").read_bytes(), b"route")
            self.fs("rename", "/Storage/Trip", "/Archive/Trip")
            self.step()
            self.step()
            self.assert_tree(ids, "Trip", self.archive)
            self.assertFalse((rt.FOLDER / "Storage/Trip").exists())
            self.assert_recovered("Folders")
            self.assertEqual(self.read("/Archive/Trip/Maps/map.txt"), b"route")
            self.assertEqual(self.drive.changes, [ids[0]] * 3)

    def test_only_parent_is_trashed_and_the_local_tree_is_kept_together(self):
        with self.desktop():
            ids = self.tree()
            self.trash("/Kit")
            self.step()
            self.step()
            self.assertEqual(self.drive.changes, [ids[0]])
            self.assertFalse((rt.FOLDER / "Kit").exists())
            self.assert_recovered("Removed")
            for ident in ids:
                item = self.drive.info(ident)
                self.assertTrue(item["trashed"])
                self.assertEqual(item["explicitlyTrashed"], ident == ids[0])
            self.assertEqual(self.drive.create_count, 2)

    def test_other_desktop_renames_and_trashes_the_original_upload_tree(self):
        with self.desktop("a"):
            ids = self.tree()
        with self.desktop("b"):
            self.fs("rename", "/DriveDrop/Kit", "/DriveDrop/Trip")
        with self.desktop("a"):
            self.step()
            self.assertFalse((rt.FOLDER / "Kit").exists())
            self.assertEqual((rt.FOLDER / "Trip/Maps/map.txt").read_bytes(), b"route")
            self.assert_tree(ids, "Trip", self.drive.root)
        with self.desktop("b"):
            self.trash("/DriveDrop/Trip")
        with self.desktop("a"):
            self.step()
            self.step()
            self.assertFalse((rt.FOLDER / "Trip").exists())
            self.assert_recovered("Removed")
            self.assertEqual(self.drive.changes, [ids[0]] * 2)
            self.assertEqual(self.drive.create_count, 2)

    def test_other_desktop_moves_upload_tree_out_of_app_folder(self):
        with self.desktop("a"):
            ids = self.tree()
        with self.desktop("b"):
            self.fs("rename", "/DriveDrop/Kit", "/Archive/Kit")
        with self.desktop("a"):
            self.step()
            self.step()
            self.assertFalse((rt.FOLDER / "Kit").exists())
            self.assert_recovered("Folders")
            self.assert_tree(ids, "Kit", self.archive)
            self.assertEqual(self.read("/Archive/Kit/list.txt"), b"supplies")

    def test_cloud_only_folder_move_and_trash_do_not_fetch_child_contents(self):
        album = self.drive.create_folder("root", "Album")["id"]
        photo = self.drive.put("photo.jpg", b"large photo", album)
        with self.desktop():
            self.fs("rename", "/Album", "/Archive/Photos")
            self.assert_location(album, "Photos", self.archive)
            self.assert_location(photo, "photo.jpg", album)
            with self.assertRaises(OSError) as error:
                self.fs("rmdir", "/Archive/Photos")
            self.assertEqual(error.exception.errno, errno.ENOTEMPTY)
            self.trash("/Archive/Photos")
            self.step()
            self.assertEqual(self.drive.changes, [album, album])
            self.assertTrue(self.drive.info(photo)["trashed"])
            self.assertEqual(self.drive.downloads, [])

    def test_roots_and_read_only_parent_cannot_be_modified(self):
        self.drive.meta[self.archive]["capabilities"]["canAddChildren"] = False
        with self.desktop():
            for path in ("/", "/DriveDrop", "/Shared with me", "/Shared drives"):
                with self.subTest(path=path), self.assertRaises(OSError):
                    self.fs("rename", path, "/Moved")
                with self.subTest(trash=path), self.assertRaises(OSError):
                    self.trash(path)
            with self.assertRaises(OSError):
                self.fs("mkdir", "/Archive/Forbidden", 0o700)
            self.assertEqual(self.drive.changes, [])
            self.assertEqual(self.drive.browse(self.archive), [])

    def test_existing_destination_and_cycles_are_rejected_before_moving_any_children(self):
        other = self.drive.create_folder(self.archive, "Taken")["id"]
        with self.desktop():
            ids = self.tree()
            with self.assertRaises(OSError):
                self.fs("mkdir", "/Kit", 0o700)
            for destination in ("/Kit/Maps/Loop", "/DriveDrop/Kit/Maps/Loop", "/Archive/Taken"):
                with self.subTest(dest=destination), self.assertRaises(OSError):
                    self.fs("rename", "/Kit", destination)
            self.assert_location(other, "Taken", self.archive)
            self.assert_tree(ids, "Kit", self.drive.root)
            self.assertEqual(self.drive.changes, [])

    def test_writer_then_dirty_descendant_prevents_parent_rename_or_trash(self):
        with self.desktop():
            ids = self.tree()
            path = "/Kit/Maps/map.txt"
            handle = self.fs.open(path, os.O_RDWR)
            try:
                with self.assertRaises(OSError):
                    self.fs("rename", "/Kit", "/Trip")
                with self.assertRaises(OSError):
                    self.trash("/Kit")
            finally:
                self.fs.release(path, handle)
            self.write(b"unfinished", path)
            with self.assertRaises(OSError):
                self.fs("rename", "/Kit", "/Trip")
            with self.assertRaises(OSError):
                self.trash("/Kit")
            self.assert_tree(ids, "Kit", self.drive.root)
            self.assertEqual(self.drive.changes, [])
            self.assertEqual(self.read(path), b"unfinished")
            self.step()
            self.assertEqual(self.drive.data[ids[-1]], b"unfinished")

    def test_incoming_parent_trash_leaves_unsynced_descendant_in_place(self):
        with self.desktop():
            ids = self.tree()
            self.write(b"pending", "/Kit/Maps/map.txt")
            self.drive.trash_folder(self.drive.info(ids[0]))
            self.step("Retrying")
            self.assertEqual((rt.FOLDER / "Kit/Maps/map.txt").read_bytes(), b"pending")
            self.assertEqual(self.drive.data[ids[-1]], b"route")
            self.assertEqual(self.drive.create_count, 2)

    def test_pending_virtual_upload_stops_parent_trash(self):
        with self.desktop():
            self.fs("mkdir", "/Archive/Box", 0o700)
            box = self.child(self.archive, "Box")
            self.create("/Archive/Box/queued.txt", b"queued")
            with self.assertRaises(OSError):
                self.trash("/Archive")
            self.assertEqual(self.drive.changes, [])
            self.step()
            self.assertEqual(self.drive.data[self.child(box, "queued.txt")], b"queued")

    def test_interrupted_directory_move_recovers_before_scanning_children(self):
        with self.desktop():
            ids = self.tree()
            with (patch("drivedrop.folders._rewrite", side_effect=OSError("interrupted")),
                  self.assertRaises(OSError)):
                self.fs("rename", "/Kit", "/Renamed")
            self.assertTrue((rt.FOLDER / "Renamed").is_dir())
        with self.desktop():
            self.step()
            self.step()
            self.assert_tree(ids, "Renamed", self.drive.root)
            self.assertEqual(self.drive.changes, [ids[0]])
            self.assertEqual(self.read("/Renamed/Maps/map.txt"), b"route")

    def test_lost_folder_response_reuses_persisted_id_after_restart(self):
        with self.desktop():
            create = self.drive.create_folder
            allocated = len(self.drive.reserved)

            def lost(*args, **kwargs):
                self.assertIsNotNone(kwargs.get("ident"))
                create(*args, **kwargs)
                raise DriveError("Lost response")

            with patch.object(self.drive, "create_folder", side_effect=lost), self.assertRaises(OSError):
                self.fs("mkdir", "/Pending", 0o700)
            ident = self.child(self.drive.root, "Pending")
        with self.desktop():
            self.step()
            self.step()
            self.assertTrue((rt.FOLDER / "Pending").is_dir())
            self.assertEqual(self.child(self.drive.root, "Pending"), ident)
            self.assertEqual(self.drive.reserved[allocated:], [ident])

    def test_cloud_upload_recovers_after_lost_response_without_creating_a_duplicate(self):
        with self.desktop():
            self.create("/Archive/new.txt", b"saved once")
            upload = self.drive.upload_to

            def lost(*args, **kwargs):
                upload(*args, **kwargs)
                raise DriveError("Lost response")

            with patch.object(self.drive, "upload_to", side_effect=lost):
                self.step("Retrying")
            ident = self.child(self.archive, "new.txt")
        with self.desktop():
            self.step()
            self.step()
            self.assertEqual(self.child(self.archive, "new.txt"), ident)
            self.assertEqual(self.read("/Archive/new.txt"), b"saved once")
            self.assertEqual(self.drive.create_count, 1)

    def test_second_machine_lists_top_level_folders_and_acts_on_same_ids(self):
        with self.desktop("a"):
            ids = self.tree()
            self.fs("mkdir", "/Empty", 0o700)
        with self.desktop("b"):
            self.assertTrue({"Kit", "Empty"} <= set(self.fs.readdir("/", 0)))
            self.assertIn("map.txt", self.fs.readdir("/Kit/Maps", 0))
            self.assertFalse((rt.FOLDER / "Kit").exists())
            self.assertEqual(self.drive.downloads, [])
            self.fs("rename", "/Kit", "/Trip")
            self.assert_tree(ids, "Trip", self.drive.root)
            self.fs("mkdir", "/Trip/More", 0o700)
            self.create("/Trip/More/new.txt", b"from b")
            self.step()
        with self.desktop("a"):
            self.step()
            self.assertIn("More", self.fs.readdir("/Trip", 0))
            self.assertEqual(self.read("/Trip/More/new.txt"), b"from b")
            self.assertEqual((rt.FOLDER / "Trip/Maps/map.txt").read_bytes(), b"route")

    def test_busy_incoming_deletion_does_not_block_a_separate_folder(self):
        with self.desktop():
            ids = self.tree()
            self.write(b"my edit", "/Kit/Maps/map.txt")
            self.drive.trash_folder(self.drive.info(ids[0]))
            self.fs("mkdir", "/Other", 0o700)
            self.create("/Other/later.txt", b"separate")
            self.step("Retrying")
            other = self.child(self.drive.root, "Other")
            self.assertEqual(self.drive.data[self.child(other, "later.txt")], b"separate")
            self.assertEqual((rt.FOLDER / "Kit/Maps/map.txt").read_bytes(), b"my edit")
            self.assertEqual(self.drive.data[ids[-1]], b"route")

    def test_pending_file_never_follows_a_moved_ancestor_into_a_shared_folder(self):
        with self.desktop():
            self.fs("mkdir", "/Archive/Box", 0o700)
            self.create("/Archive/Box/private.txt", b"private")
            shared = self.drive.create_folder("root", "Public")["id"]
            self.drive.relocate_folder(self.drive.info(self.archive), "Archive", shared)
            self.step("Retrying")
            self.assertEqual(self.drive.data, {})
            self.assertEqual(self.read("/Archive/Box/private.txt"), b"private")
            self.drive.relocate_folder(self.drive.info(self.archive), "Archive", "root")
            self.step()
            self.assertEqual(list(self.drive.data.values()), [b"private"])

    def test_failed_move_of_queued_file_preserves_upload_job(self):
        with self.desktop():
            self.create("/Archive/note.txt", b"keep")
            self.fs("mkdir", "/Occupied", 0o700)
            with self.assertRaises(OSError):
                self.fs("rename", "/Archive/note.txt", "/Occupied")
            self.step()
            self.assertEqual(self.drive.data[self.child(self.archive, "note.txt")], b"keep")

    def test_cannot_trash_an_ancestor_of_the_app_folder(self):
        self.drive.meta[self.drive.root]["parents"] = [self.archive]
        with self.desktop():
            with self.assertRaises(OSError):
                self.trash("/Archive")
            self.assertFalse(self.drive.info(self.drive.root)["trashed"])
            self.assertEqual(self.drive.changes, [])

    def test_two_folders_with_same_name_remain_distinguishable(self):
        with self.desktop():
            ids = self.tree()
            other = self.drive.create_folder(ids[0], "Maps")["id"]
            self.drive.put("other.txt", b"not mine", other)
            self.fs.dirs.clear()
            names = self.fs.readdir("/Kit", 0)
            alias, = [n for n in names if n.startswith("Maps (Drive ")]
            self.assertIn("Maps", names)
            self.assertEqual(self.read(f"/Kit/{alias}/other.txt"), b"not mine")
            self.assertEqual(self.read("/Kit/Maps/map.txt"), b"route")

    def test_replacement_folder_with_the_same_name_cannot_receive_the_move(self):
        with self.desktop():
            self.fs("mkdir", "/Kit", 0o700)
            kit = self.child(self.drive.root, "Kit")
            source = self.drive.put("source.txt", b"original", "root")
            self.fs.dirs.clear()
            self.drive.relocate_folder(self.drive.info(kit), "Trip")
            replacement = self.drive.create_folder(self.drive.root, "Kit", tagged=True)["id"]
            with self.assertRaises(OSError):
                self.fs("rename", "/source.txt", "/Kit/source.txt")
            self.assert_location(source, "source.txt", "root")
            self.assertEqual(self.drive.browse(replacement), [])
            self.step()
            self.assertTrue((rt.FOLDER / "Trip").is_dir())
            self.assertFalse((rt.FOLDER / "Kit").exists())
            self.assertTrue({"Trip", "Kit"} <= set(self.fs.readdir("/", 0)))
