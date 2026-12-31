# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Two independent homes and journals sharing an in-memory Drive."""
from contextlib import closing, contextmanager
import errno
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from drivedrop import browser, filesystem, runtime as rt, sync
from drivedrop.drive import DriveError, ItemError
from tests.test_sync import MemoryDrive


class EditableDrive(MemoryDrive):
    def __init__(self):
        super().__init__()
        self.updates = []
        self.create_count = 0

    def put(self, name, data, parent=None):
        ident = super().put(name, data, parent)
        self.meta[ident].update(capabilities=dict(canEdit=True, canModifyContent=True, canDownload=True, canTrash=True))
        return ident

    def close(self):
        pass

    def trash(self, item):
        self.meta[item["id"]]["trashed"] = True
        return self.info(item["id"])

    def snapshot(self, root_id):
        return [i for i in super().snapshot(root_id) if not i.get("trashed")]

    def info(self, ident):
        if ident not in self.meta:
            raise ItemError("File no longer present.")
        return self.meta[ident].copy()

    def browse(self, parent, drive_id=None):
        return [item.copy() for item in self.meta.values() if parent in item["parents"]]

    def upload(self, *args):
        self.create_count += 1
        return super().upload(*args)

    def update(self, ident, stream, size, mime, baseline, digest, expected):
        assert expected["id"] == ident and expected["name"] == self.meta[ident]["name"]
        assert expected.get("parents") == self.meta[ident].get("parents")
        data = stream.read()
        assert len(data) == size and baseline == self.meta[ident]["md5Checksum"]
        self.edit(ident, data)
        assert self.meta[ident]["md5Checksum"] == digest
        self.updates.append(ident)
        return self.info(ident)


class EditTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.drive = EditableDrive()
        self.key = self.drive.put("note.txt", b"first", "root")
        self.cfg = dict(client_id=rt.cloud.CLIENT, key="account", root_id=self.drive.root,
                        user_id="user", paused=False)
        self.enterContext(patch.object(sync, "SETTLE", 0))
        self.enterContext(patch.object(rt, "open_session", return_value=self.drive))

    @contextmanager
    def desktop(self, name="a"):
        home = self.base / name
        folder = home / "DriveDrop"
        folder.mkdir(parents=True, exist_ok=True)
        state = home / "state"
        with (patch.object(Path, "home", return_value=home),
              patch.multiple(rt, STATE=state, FOLDER=folder, WAKE=state / "check",
                             CONFIG=state / "cfg", STATUS=state / "status")):
            rt.write(rt.CONFIG, self.cfg)
            self.cache = browser.downloads(self.cfg)
            self.copy = self.cache / "note.txt"
            self.fd = os.open(folder, sync.DIR_FLAGS)
            self.fs = filesystem.DriveFiles(self.cfg, self.fd, preview=lambda: False)
            try:
                yield self.fs
            finally:
                self.fs.destroy("/")
                os.close(self.fd)

    def step(self, expected="Ready"):
        with closing(rt.Worker(self.cfg, SimpleNamespace(fd=self.fd, check=lambda: None))) as worker:
            worker.step()
            self.assertEqual(worker.status["phase"], expected, worker.status)
            return worker.status["detail"]

    def read(self, path="/note.txt"):
        key = self.fs.open(path, os.O_RDONLY)
        try:
            return self.fs.read(path, 1024, 0, key)
        finally:
            self.fs.release(path, key)

    def write(self, data, path="/note.txt"):
        key = self.fs.open(path, os.O_RDWR | os.O_TRUNC)
        try:
            self.fs.write(path, data, 0, key)
            self.fs.fsync(path, False, key)
        finally:
            self.fs.release(path, key)

    def replace(self, data, path="/note.txt"):
        temp = str(Path(path).with_name(".goutputstream-TEST"))
        key = self.fs.create(temp, 0o600)
        self.fs.write(temp, data, 0, key)
        self.fs.release(temp, key)
        self.fs.rename(temp, path)

    def test_two_machines_edit_and_refresh_in_both_directions(self):
        for name in ("a", "b"):
            with self.desktop(name):
                self.assertEqual(self.read(), b"first")
        with self.desktop():
            self.write(b"a changed length")
            self.assertEqual(self.read(), b"a changed length")
            self.assertEqual(self.fs.getxattr("/note.txt", filesystem.STATUS), b"downloaded")
            self.step()
            self.step()
        with self.desktop("b"):
            self.step()
            self.assertEqual(self.copy.read_bytes(), b"a changed length")
            self.assertEqual(self.read(), b"a changed length")
            self.replace(b"b returned edits")
            self.step()
        with self.desktop():
            self.step()
            self.assertEqual(self.read(), b"b returned edits")
            self.assertEqual(self.fs.getxattr("/note.txt", filesystem.STATUS), b"downloaded,synced")
            self.assertEqual(list(self.cache.iterdir()), [self.copy])
        self.assertEqual(self.drive.updates, [self.key, self.key])
        self.assertEqual(self.drive.create_count, 0)
        self.assertEqual(list(self.drive.data), [self.key])

    def test_nested_atomic_saves_and_direct_truncate(self):
        key = self.drive.put("letter.txt", b"one")
        path = "/DriveDrop/letter.txt"
        with self.desktop():
            self.assertEqual(self.read(path), b"one")
            self.replace(b"private text", path)
            self.assertEqual(self.read(path), b"private text")
            self.step()
            self.fs.truncate(path, 0)
            self.step()
            self.assertEqual(self.drive.data[key], b"")
            self.assertEqual(self.drive.updates, [key, key])
            self.assertEqual(list(rt.FOLDER.iterdir()), [])

    def test_editor_backups_survive_a_remount_and_never_upload(self):
        self.drive.put("draft.txt", b"before")
        with self.desktop():
            self.read("/DriveDrop/draft.txt")
            self.fs.link("/DriveDrop/draft.txt~", "/DriveDrop/draft.txt")
            with self.assertRaises(OSError):
                self.fs.create("/DriveDrop/data.sqlite", 0o600)
        with self.desktop():
            self.assertEqual(self.read("/DriveDrop/draft.txt~"), b"before")
            self.step()
            self.assertEqual(self.drive.create_count, 0)
            self.fs.unlink("/DriveDrop/draft.txt~")

    def test_old_upload_history_uses_only_a_known_id(self):
        key = self.drive.put("earlier.txt", b"old")
        with self.desktop():
            path = rt.FOLDER / "earlier.txt"
            path.write_bytes(b"old")
            with closing(sync.Journal(rt.journal_path(self.cfg))) as db:
                db.record(self.drive.meta[key], path.name, sync.signature(path.stat()))
                db.db.execute("DELETE FROM copies")
            path.write_bytes(b"saved after upgrade")
            self.step()
            self.assertEqual(self.drive.updates, [key])
            self.assertEqual(self.drive.create_count, 0)

    def test_only_selected_id_changes_even_when_names_collide(self):
        other = self.drive.put("note.txt", b"second", "root")
        with self.desktop():
            alias, = [n for n in self.fs.readdir("/", 0) if "(Drive " in n]
            self.assertEqual(self.read("/" + alias), b"second")
            self.write(b"revision", "/" + alias)
            self.step()
            self.assertEqual(self.read(), b"first")
            self.assertEqual(self.drive.updates, [other])

    def test_conflicting_offline_saves_never_fork_or_overwrite(self):
        with self.desktop():
            self.read()
            self.write(b"from laptop")
        with self.desktop("b"):
            self.write(b"from desktop")
            self.step()
        with self.desktop():
            self.assertIn("Both copies changed", self.step("Retrying"))
            self.assertEqual(self.read(), b"from laptop")
            self.step("Retrying")
            self.assertEqual(self.drive.data, {self.key: b"from desktop"})
            self.assertEqual(list(self.cache.iterdir()), [self.copy])
            self.assertEqual(self.drive.create_count, 0)

    def test_editor_based_on_older_generation_cannot_silently_replace_newer_bytes(self):
        with self.desktop():
            self.read()
            self.drive.edit(self.key, b"changes pulled")
            self.step()
            self.assertEqual(self.copy.read_bytes(), b"changes pulled")
            with self.assertRaisesRegex(OSError, "Stale"):
                self.write(b"stale")
            self.assertEqual(self.read(), b"changes pulled")
            self.write(b"reconciled")
            self.step()
            self.assertEqual(self.drive.data[self.key], b"reconciled")

    def test_new_local_upload_becomes_editable_and_receives_other_machine_updates(self):
        with self.desktop():
            path = rt.FOLDER / "new.txt"
            path.write_bytes(b"hello")
            self.step()
            key, = set(self.drive.data) - {self.key}
            self.replace(b"world", "/new.txt")
            self.step()
            self.assertEqual(self.read("/new.txt"), b"world")
            self.drive.edit(key, b"remote version")
            self.step()
            with self.assertRaises(OSError):
                self.write(b"old", "/new.txt")
            self.assertEqual(path.read_bytes(), b"remote version")
            self.assertEqual(self.drive.updates, [key])
            self.assertEqual(self.drive.create_count, 1)

    def test_deleting_then_reusing_local_path_cannot_overwrite_original(self):
        with self.desktop():
            path = rt.FOLDER / "local.txt"
            path.write_bytes(b"keep")
            self.step()
            key, = set(self.drive.data) - {self.key}
            self.fs.unlink("/local.txt")
            self.assertTrue(self.drive.meta[key]["trashed"])
            path.write_bytes(b"unrelated")
            self.step()
            self.assertEqual(self.drive.data[key], b"keep")
            self.assertEqual(self.drive.updates, [])

    def test_deduplication_cannot_steal_edit_binding(self):
        key = self.drive.put("book.txt", b"contents")
        with self.desktop():
            self.read("/DriveDrop/book.txt")
            (rt.FOLDER / "book.txt").write_bytes(b"contents")
            self.assertIn("another location", self.step("Retrying"))
            self.write(b"correct", "/DriveDrop/book.txt")
            self.step("Retrying")
            self.assertEqual(self.drive.updates, [key])
            self.assertEqual(self.drive.create_count, 0)

    def test_writer_lock_blocks_premature_upload_and_busy_replace(self):
        with self.desktop():
            fh = self.fs.open("/note.txt", os.O_RDWR)
            try:
                self.fs.write("/note.txt", b"unfinished", 0, fh)
                self.step("Waiting")
                with self.assertRaises(BlockingIOError):
                    self.replace(b"other")
                self.assertEqual(self.drive.updates, [])
            finally:
                self.fs.release("/note.txt", fh)
            self.step()
            self.assertEqual(self.drive.updates, [self.key])

    def test_confirmed_emblem_after_save_needs_no_new_listing(self):
        with self.desktop():
            self.read()
            self.replace(b"changed")
            self.assertEqual(self.fs.getxattr("/note.txt", filesystem.STATUS), b"downloaded")
            self.step()
            self.assertEqual(self.fs.getxattr("/note.txt", filesystem.STATUS), b"downloaded,synced")

    def test_save_during_outage_is_queued_until_connection_recovers(self):
        with self.desktop():
            self.read()
            with (patch.object(self.drive, "info", side_effect=DriveError("offline")),
                  patch.object(self.drive, "browse", side_effect=DriveError("offline"))):
                self.replace(b"work offline")
                self.step("Retrying")
                self.assertEqual(self.copy.read_bytes(), b"work offline")
            self.step()
            self.assertEqual(self.drive.data, {self.key: b"work offline"})

    def test_lost_response_and_restart_do_not_repeat_update(self):
        def lost(*args):
            update(*args)
            raise DriveError("Connection lost")
        update = self.drive.update
        with self.desktop(), patch.object(self.drive, "update", side_effect=lost):
            self.write(b"saved")
            self.step("Retrying")
        with self.desktop():
            self.step()
            self.assertEqual(self.read(), b"saved")
            self.assertEqual(self.drive.updates, [self.key])

    def test_edited_again_during_upload_is_still_pending(self):
        def changed(*args):
            self.copy.write_bytes(b"second edit")
            return update(*args)
        with self.desktop():
            self.write(b"first edit")
            update = self.drive.update
            with patch.object(self.drive, "update", side_effect=changed):
                self.step()
            self.assertEqual(self.drive.data[self.key], b"first edit")
            self.step()
            self.assertEqual(self.drive.data[self.key], b"second edit")
            self.assertEqual(self.drive.updates, [self.key, self.key])

    def test_local_change_during_download_preserves_both(self):
        with self.desktop():
            self.read()
            self.drive.edit(self.key, b"remote changed")
            fetch = self.drive.download
            def collision(*args):
                fetch(*args)
                self.copy.write_bytes(b"local changed")
            with patch.object(self.drive, "download", side_effect=collision):
                self.step("Retrying")
            self.step("Retrying")
            self.assertEqual(self.copy.read_bytes(), b"local changed")
            self.assertEqual(self.drive.data[self.key], b"remote changed")

    def test_legacy_grant_and_google_exports_stay_read_only(self):
        with self.desktop():
            native = self.drive.put("Letter", b"native", "root")
            self.drive.meta[native].update(mimeType=browser.GOOGLE + "document")
            with self.assertRaises(OSError):
                self.write(b"export", "/Letter.docx")
        self.cfg.update(client_id="previous", browse=True)
        with self.desktop():
            with self.assertRaises(OSError) as exc:
                self.write(b"test")
            self.assertEqual(exc.exception.errno, errno.EROFS)
            self.assertEqual(self.drive.updates, [])

    def test_grant_and_identity_must_still_match_when_pushing(self):
        with self.desktop():
            self.write(b"edited")
            rt.write(rt.CONFIG, {**self.cfg, "key": "changed"})
            self.step("Retrying")
            rt.write(rt.CONFIG, self.cfg)
            self.drive.meta[self.key]["capabilities"]["canModifyContent"] = False
            self.step("Retrying")
            self.assertEqual(self.drive.data, {self.key: b"first"})
            self.assertEqual(self.copy.read_bytes(), b"edited")

    def test_symlink_replacement_never_uploads_outside_file(self):
        with self.desktop():
            self.read()
            outside = self.base / "private"
            outside.write_bytes(b"private")
            self.copy.unlink()
            self.copy.symlink_to(outside)
            self.step()
            self.assertEqual(self.drive.updates, [])
            self.assertEqual(self.drive.data[self.key], b"first")

    def test_viewer_edits_persist_and_unrelated_downloads_never_upload(self):
        with self.desktop():
            client = self.fs.client
            saved = client.open(browser.Entry(self.drive.info(self.key)))
            saved.local.write_bytes(b"viewer edit")
            (self.cache / "unrelated").write_bytes(b"another")
            self.step()
            self.assertEqual(self.drive.data, {self.key: b"viewer edit"})
            self.assertEqual(self.drive.create_count, 0)
