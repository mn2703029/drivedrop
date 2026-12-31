# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""FUSE callbacks with a temporary local tree and an in-memory Google Drive."""
from contextlib import closing, contextmanager
import errno
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from drivedrop import browser, filesystem, runtime as rt, sync
from drivedrop.drive import Drive, DriveError, FOLDER
from tests.test_sync import MemoryDrive


class FilesystemTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=home))
        self.root = home / "DriveDrop"
        self.root.mkdir()
        state = home / "state"
        self.enterContext(patch.multiple(rt, STATE=state, CONFIG=state / "account.json",
                                          FOLDER=self.root, WAKE=state / "check-now"))
        self.remote = MemoryDrive()
        self.cfg = dict(key="key", client_id=rt.cloud.CLIENT, user_id="alice",
                        root_id=self.remote.root, email="me@example.com", paused=False)
        rt.write(rt.CONFIG, self.cfg)
        self.drive = Mock(spec=Drive)
        self.drive.info.side_effect = lambda ident: self.remote.meta[ident].copy()
        self.drive.browse.side_effect = self.browse
        self.drive.download.side_effect = self.remote.download
        self.drive.export.side_effect = lambda ident, mime, stream: stream.write(b"exported")
        self.enterContext(patch.object(rt, "open_session", return_value=self.drive))
        self.fd = os.open(self.root, os.O_DIRECTORY | os.O_RDONLY)
        self.addCleanup(os.close, self.fd)
        self.preview = Mock(return_value=False)
        self.fs = filesystem.DriveFiles(self.cfg, self.fd, preview=self.preview)
        self.addCleanup(self.fs.destroy, "/")
        self.cache = browser.downloads(self.cfg)

    def browse(self, parent, drive_id=None):
        return [item.copy() for item in self.remote.meta.values()
                if parent in item.get("parents", [])]

    def document(self):
        ident = self.remote.mkdir("root", "Report")["id"]
        self.remote.meta[ident].update(mimeType=browser.GOOGLE + "document", version="1",
                                       size="12345")
        return ident

    def status(self, path):
        return self.fs.getxattr(path, filesystem.STATUS)

    @contextmanager
    def opened(self, path, flags=os.O_RDONLY):
        handle = self.fs.open(path, flags)
        try:
            yield handle
        finally:
            self.fs.release(path, handle)

    def read(self, path):
        with self.opened(path) as fh:
            return self.fs.read(path, 4096, 0, fh)

    def no_content(self):
        self.drive.download.assert_not_called()
        self.drive.export.assert_not_called()
        self.assertFalse(self.cache.exists())

    def check_error(self, expected, func, *args):
        with self.assertRaises(OSError) as err:
            func(*args)
        self.assertEqual(err.exception.errno, expected)

    def test_changed_size_cannot_truncate_or_pad_a_cached_read(self):
        key = self.remote.put("live.txt", b"short", "root")
        with self.opened("/live.txt") as handle:
            self.remote.edit(key, b"updated plus more")
            self.check_error(errno.ESTALE, self.fs.read, "/live.txt", 5, 0, handle)
        self.assertEqual(self.read("/live.txt"), b"updated plus more")

    def test_listing_a_changed_folder_shortcut_never_downloads_bytes(self):
        key = self.remote.put("text", b"keep online", "root")
        alias = self.remote.mkdir("root", "Alias")["id"]
        self.remote.meta[alias].update(mimeType=browser.SHORTCUT,
             shortcutDetails=dict(targetId=key, targetMimeType=FOLDER))
        self.check_error(errno.ENOTDIR, self.fs.readdir, "/Alias", 0)
        self.no_content()

    def test_original_removed_on_drive_loses_confirmation_without_reupload(self):
        local = self.root / "letter.txt"
        local.write_bytes(b"example")
        key = self.remote.put(local.name, b"example")
        with closing(sync.Journal(rt.journal_path(self.cfg))) as j:
            j.record(self.remote.meta[key], local.name, sync.signature(local.stat()))
            self.assertEqual(self.status("/letter.txt"), b"synced")
            del self.remote.meta[key]
            worker = sync.Exchange(self.remote, self.root, self.remote.root, j, on_demand=True,
                                   local_fd=self.fd)
            self.assertEqual(worker.run(), (0, 0, 0))
            self.assertTrue(worker.confirmations_changed)
            self.assertEqual(self.status("/letter.txt"), b"")

    def test_mount_readdir_supplies_types_without_downloading(self):
        self.remote.put("online.bin", b"data", "root")
        self.remote.put("nested", b"data")
        self.document()
        self.fs.typed_entries = True
        with patch.object(self.drive, "info", side_effect=AssertionError):
            listing = self.fs.readdir("/", 0)
            self.assertEqual([x[0] for x in listing[:2]], [".", ".."])
            self.assertTrue(all(offset == 0 for _, _, offset in listing))
            kinds = {name: attrs["st_mode"] for name, attrs, _ in listing}
            for name in (".", "..", "DriveDrop", "Shared with me", "Shared drives"):
                self.assertEqual(kinds[name], stat.S_IFDIR)
            for name in ("online.bin", "Report.docx"):
                self.assertEqual(kinds[name], stat.S_IFREG)
            self.assertIn(("nested", {"st_mode": stat.S_IFREG}, 0),
                          self.fs.readdir("/DriveDrop", 0))
        self.no_content()

    def test_typed_local_and_staged_entries_keep_visible_names(self):
        (self.root / "draft").write_bytes(b"draft")
        (self.root / "photos").mkdir()
        (self.root / "link").symlink_to("draft")
        self.fs.scratch[("shown.txt",)] = ("draft",)
        self.fs.typed_entries = True
        kinds = {n: a["st_mode"] for n, a, _ in self.fs.readdir("/", 0)}
        self.assertEqual(kinds["photos"], stat.S_IFDIR)
        self.assertEqual(kinds["shown.txt"], stat.S_IFREG)
        self.assertNotIn("link", kinds)
        self.assertNotIn("draft", kinds)
        self.no_content()

    def test_listing_and_status_use_metadata_only(self):
        self.remote.put("movie", b"x" * 1024, "root")
        self.document()
        self.remote.put("nested", b"data")
        self.assertEqual(self.status("/movie"), b"")
        self.drive.browse.assert_not_called()
        self.assertCountEqual(self.fs.readdir("/", 0),
                              [".", "..", "DriveDrop", "movie", "Report.docx",
                               "Shared with me", "Shared drives"])
        attrs = self.fs.getattr("/movie")
        self.assertEqual(attrs["st_mode"], stat.S_IFREG | 0o400)
        self.assertEqual(attrs["st_size"], 1024)
        self.assertEqual(attrs["st_blocks"], 0)
        self.assertEqual(self.fs.getattr("/DriveDrop")["st_mode"], stat.S_IFDIR | 0o500)
        self.assertEqual(self.fs.listxattr("/movie"), [filesystem.STATUS])
        self.check_error(errno.ENODATA, self.fs.getxattr, "/movie", "user.other")
        for path in ["/", "/DriveDrop", "/Shared with me", "/nope"]:
            self.assertEqual(self.status(path), b"")
        for path in ["/movie", "/Report.docx"]:
            self.assertEqual(self.status(path), b"cloud")
        self.drive.browse.assert_called_once_with("root", None)
        self.assertCountEqual(self.fs.readdir("/DriveDrop", 0), [".", "..", "nested"])
        self.assertEqual(self.status("/DriveDrop/nested"), b"cloud")
        self.drive.browse.assert_called_with(self.remote.root, None)
        self.drive.info.assert_not_called()
        self.no_content()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_only_first_read_fetches_selected_file_and_cached_copy_is_distinct(self):
        key = self.remote.put("read", b"0123456789", "root")
        self.remote.put("other", b"untouched", "root")
        with self.opened("/read") as fh:
            self.assertEqual(self.fs.read("/read", 0, 0, fh), b"")
            self.no_content()
            self.assertEqual(self.fs.read("/read", 3, 2, fh), b"234")
            self.assertEqual(self.fs.read("/read", 100, 8, fh), b"89")
            self.assertEqual(self.fs.getattr("/read", fh)["st_mode"], stat.S_IFREG | 0o400)
            self.assertEqual(self.fs.read("/read", 1, 10, fh), b"")
            self.check_error(errno.EROFS, self.fs.write, "/read", b"new", 0, fh)
            self.check_error(errno.EROFS, self.fs.truncate, "/read", 0, fh)
        self.assertEqual(self.read("/read"), b"0123456789")
        self.drive.download.assert_called_once()
        self.assertEqual(self.drive.download.call_args.args[0], key)
        self.assertEqual(self.status("/read"), b"downloaded,synced")
        self.assertEqual(self.status("/other"), b"cloud")
        self.assertGreater(self.fs.getattr("/read")["st_blocks"], 0)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertFalse(rt.WAKE.exists())
        self.assertTrue(self.fs.pulse.exists())
        (self.cache / "read").write_bytes(b"edited locally")
        self.assertEqual(self.status("/read"), b"downloaded")
        self.assertEqual(self.read("/read"), b"0123456789")
        self.assertEqual((self.cache / "read").read_bytes(), b"edited locally")
        self.assertEqual(self.drive.download.call_count, 2)
        self.assertEqual(self.fs.handles, {})

    def test_preview_cannot_trigger_download_export_or_false_empty_success(self):
        self.preview.return_value = True
        self.document()
        self.remote.put("image.jpg", b"image", "root")
        self.remote.put("empty", b"", "root")
        for path in ("/image.jpg", "/Report.docx", "/empty"):
            with self.subTest(path=path), self.opened(path) as fh:
                self.check_error(errno.EACCES, self.fs.read, path, 64, 0, fh)
        self.drive.info.assert_not_called()
        self.no_content()
        self.preview.return_value = False
        self.assertEqual(self.read("/image.jpg"), b"image")
        self.assertEqual(self.read("/empty"), b"")
        self.assertTrue((self.cache / "empty").is_file())

    def test_recognize_thumbnailers_and_indexers_without_blocking_normal_copies(self):
        with (patch.object(filesystem, "fuse_get_context", return_value=(1, 1, 123)),
              patch.object(Path, "read_text") as comm, patch.object(os, "readlink") as exe):
            for name, executable, preview in [
                ("localsearch-3", "/usr/libexec/localsearch-3", True),
                ("worker", "/usr/libexec/custom-thumbnailer", True),
                ("glycin-image", "/usr/bin/helper", True),
                ("cp", "/usr/bin/cp", False),
                ("nautilus", "/usr/bin/nautilus", False),
            ]:
                with self.subTest(name=name):
                    comm.return_value, exe.return_value = name, executable
                    self.assertIs(filesystem._preview(), preview)

    def test_export_uses_actual_length_and_direct_io_without_mounting(self):
        key = self.document()
        # Exercise the open callback without constructing a libfuse session.
        mount = object.__new__(filesystem._Mount)
        mount.raw_fi, mount.operations, mount.encoding = False, self.fs, "utf-8"
        fi = SimpleNamespace(flags=os.O_RDONLY, direct_io=0)
        self.assertEqual(mount.open(b"/Report.docx", SimpleNamespace(contents=fi)), 0)
        try:
            self.assertEqual(fi.direct_io, 1)
            self.assertEqual(self.fs.getattr("/Report.docx", fi.fh)["st_size"], 8)
            self.assertEqual(self.fs.read("/Report.docx", 100, 0, fi.fh), b"exported")
        finally:
            self.fs.release("/Report.docx", fi.fh)
        self.drive.export.assert_called_once()
        self.assertEqual(self.drive.export.call_args.args[0], key)
        self.assertEqual(self.status("/Report.docx"), b"downloaded,synced")
        self.drive.download.assert_not_called()

    def test_local_create_write_truncate_rename_and_remove_wake_worker(self):
        # Older read-only connections retain the local-only upload tree.
        self.cfg.update(client_id="legacy", browse=True)
        rt.write(rt.CONFIG, self.cfg)
        self.fs.mkdir("/local", 0o700)
        rt.WAKE.unlink()
        path = "/local/draft"
        fh = self.fs.create(path, 0o600)
        try:
            self.assertEqual(self.fs.write(path, b"hello world", 0, fh), 11)
            self.assertEqual(self.fs.write(path, b"H", 0, fh), 1)
            self.fs.truncate(path, 5, fh)
            self.fs.fsync(path, False, fh)
            self.assertFalse(rt.WAKE.exists())
        finally:
            self.fs.release(path, fh)
        self.assertTrue(rt.WAKE.exists())
        self.assertEqual(self.read(path), b"Hello")
        self.assertEqual(self.status(path), b"")
        with self.opened(path, os.O_WRONLY | os.O_APPEND) as fh:
            self.assertEqual(self.fs.write(path, b"!", 5, fh), 1)
        self.assertEqual(self.read(path), b"Hello!")
        self.fs.truncate(path, 2)
        self.fs.chmod(path, 0o640)
        times = (1700000000000000000, 1700000000000000020)
        self.fs.utimens(path, times)
        self.assertEqual(self.fs.getattr(path)["st_mtime"], times[1])
        self.fs.rename(path, "/local/renamed")
        self.assertEqual(self.read("/local/renamed"), b"He")
        self.assertEqual(self.fs.readdir("/local", 0), [".", "..", "renamed"])
        self.fs.unlink("/local/renamed")
        self.fs.rmdir("/local")
        self.assertEqual(list(self.root.iterdir()), [])
        self.drive.upload.assert_not_called()
        self.no_content()

    def test_publish_only_local_drivedrop_staging_files_and_never_clobber(self):
        src = "/.drivedrop-1234567890abcdef12345678.part"
        fh = self.fs.create(src, 0o600)
        try:
            self.fs.write(src, b"staged", 0, fh)
        finally:
            self.fs.release(src, fh)
        self.check_error(errno.ENOENT, self.fs.getattr, "/.other")
        self.drive.browse.assert_not_called()
        self.remote.put("taken", b"remote", "root")
        (self.root / "local").write_bytes(b"local")
        self.check_error(errno.EEXIST, self.fs.link, "/local", src)
        self.check_error(errno.EEXIST, self.fs.link, "/taken", src)
        self.check_error(errno.EPERM, self.fs.link, "/other", "/local")
        self.check_error(errno.EPERM, self.fs.link, "/dir/nested", src)
        self.fs.link("/published", src)
        self.fs.unlink(src)
        self.assertEqual(self.read("/published"), b"staged")
        self.assertEqual(self.read("/local"), b"local")
        self.no_content()

    def test_upload_record_marks_local_and_remote_synced_with_no_download(self):
        key = self.remote.put("trip.txt", b"original")
        local = self.root / "trip.txt"
        local.write_bytes(b"original")
        with closing(sync.Journal(rt.journal_path(self.cfg))) as journal:
            journal.record(self.remote.meta[key], "trip.txt", sync.signature(local.stat()))
        self.fs.readdir("/DriveDrop", 0)
        self.assertEqual(self.status("/trip.txt"), b"synced")
        self.assertEqual(self.status("/DriveDrop/trip.txt"), b"synced")
        self.assertEqual(self.read("/DriveDrop/trip.txt"), b"original")
        self.no_content()
        local.write_bytes(b"changed locally")
        self.assertEqual(self.status("/trip.txt"), b"")
        self.assertEqual(self.status("/DriveDrop/trip.txt"), b"cloud")
        self.assertEqual(self.read("/DriveDrop/trip.txt"), b"original")
        self.assertEqual(local.read_bytes(), b"changed locally")

    def test_shared_navigation_preserves_drive_id_and_avoids_recursive_fetch(self):
        self.remote.put("incoming", b"message", "shared")
        team = self.remote.mkdir("drives", "Team")["id"]
        self.remote.meta[team]["driveId"] = team
        self.remote.put("team file", b"team", team)
        self.assertIn("incoming", self.fs.readdir("/Shared with me", 0))
        self.assertIn("Team", self.fs.readdir("/Shared drives", 0))
        self.assertIn("team file", self.fs.readdir("/Shared drives/Team", 0))
        self.assertEqual(self.drive.browse.call_args_list,
                         [call("root", None), call("shared", None), call("drives", None),
                          call(team, team)])
        self.assertEqual(self.status("/Shared drives/Team/team file"), b"cloud")
        self.no_content()

    def test_folder_shortcuts_list_metadata_and_document_shortcuts_export_on_open(self):
        doc = self.document()
        self.remote.put("nested", b"content")
        for name, ident, kind in [("Alias", self.remote.root, FOLDER),
                                  ("Shortcut", doc, browser.GOOGLE + "document")]:
            key = self.remote.mkdir("root", name)["id"]
            self.remote.meta[key].update(mimeType=browser.SHORTCUT,
                                         shortcutDetails=dict(targetId=ident, targetMimeType=kind))
        names = self.fs.readdir("/", 0)
        self.assertIn("Alias", names)
        self.assertIn("Shortcut.docx", names)
        self.drive.info.assert_not_called()
        self.assertIn("nested", self.fs.readdir("/Alias", 0))
        self.drive.info.assert_called_once_with(self.remote.root)
        self.no_content()
        self.assertEqual(self.read("/Shortcut.docx"), b"exported")
        self.drive.export.assert_called_once()
        self.assertEqual(self.drive.export.call_args.args[0], doc)

    def test_collisions_preserve_both_remote_ids_virtual_entries_and_local_files(self):
        (self.root / "note.txt").write_bytes(b"local")
        (self.root / "Shared with me").mkdir()
        for data in [b"remote one", b"remote two"]:
            self.remote.put("note.txt", data, "root")
        self.remote.put("inbox", b"shared", "shared")
        names = self.fs.readdir("/", 0)
        self.assertEqual(len(names), len(set(names)))
        aliases = [n for n in names if n.startswith("note (Drive ") and n.endswith(".txt")]
        self.assertEqual(len(aliases), 2)
        self.assertEqual(self.read("/note.txt"), b"local")
        self.assertCountEqual([self.read("/" + name) for name in aliases],
                              [b"remote one", b"remote two"])
        shared, = [n for n in names if n.startswith("Shared with me (Drive ")]
        self.assertIn("inbox", self.fs.readdir("/" + shared, 0))
        self.assertEqual(self.fs.readdir("/Shared with me", 0), [".", ".."])
        self.assertEqual(names, self.fs.readdir("/", 0))

    def test_remote_is_read_only_and_local_targets_are_never_overwritten(self):
        (self.root / "one").write_bytes(b"one")
        (self.root / "two").write_bytes(b"two")
        self.remote.put("cloud", b"protected", "root")
        key = self.remote.put("restricted", b"private", "root")
        self.remote.meta[key]["capabilities"] = {"canDownload": False}
        self.check_error(errno.EACCES, self.fs.open, "/restricted", os.O_RDONLY)
        self.check_error(errno.EISDIR, self.fs.open, "/DriveDrop", os.O_RDONLY)
        for dest in ["/two", "/cloud", "/Shared drives"]:
            self.check_error(errno.EEXIST, self.fs.create, dest, 0o600)
            self.check_error(errno.EEXIST, self.fs.rename, "/one", dest)
        for op, args in [("open", ("/cloud", os.O_RDWR)), ("open", ("/cloud", os.O_TRUNC)),
                         ("create", ("/DriveDrop/new", 0o600)), ("mkdir", ("/DriveDrop/new", 0o700)),
                         ("rename", ("/cloud", "/new")), ("rename", ("/one", "/DriveDrop/new")),
                         ("utimens", ("/cloud", None)), ("chmod", ("/cloud", 0o600)),
                         ("truncate", ("/cloud", 0)), ("unlink", ("/cloud",)),
                         ("rmdir", ("/DriveDrop",)), ("symlink", ("/link", "/one"))]:
            with self.subTest(op=op, args=args):
                self.check_error(errno.EROFS, self.fs, op, *args)
        self.assertEqual((self.root / "one").read_bytes(), b"one")
        self.assertEqual((self.root / "two").read_bytes(), b"two")
        self.assertFalse(rt.WAKE.exists())
        self.no_content()

    def test_reject_unsafe_paths_and_symlinks(self):
        outside = self.root.parent / "outside"
        outside.write_bytes(b"untouched")
        (self.root / "link").symlink_to(outside)
        for path in ["relative", "/../outside", "/a/../b", "/./foo", "/nul\0", "//a", "/a/"]:
            with self.subTest(path=path):
                self.check_error(errno.EINVAL, self.fs.getattr, path)
                self.check_error(errno.EINVAL, self.fs.create, path, 0o600)
        self.assertNotIn("link", self.fs.readdir("/", 0))
        self.check_error(errno.ENOENT, self.fs.open, "/link", os.O_WRONLY | os.O_TRUNC)
        self.check_error(errno.EEXIST, self.fs.create, "/link", 0o600)
        self.assertEqual(outside.read_bytes(), b"untouched")
        self.no_content()

    def test_local_files_remain_accessible_during_outage(self):
        (self.root / "offline").write_bytes(b"local")
        self.drive.browse.side_effect = DriveError("offline")
        self.assertIn("offline", self.fs.readdir("/", 0))
        self.assertEqual(self.read("/offline"), b"local")
        with self.opened("/offline", os.O_WRONLY | os.O_TRUNC) as fh:
            self.fs.write("/offline", b"working", 0, fh)
        self.assertEqual(self.read("/offline"), b"working")
        self.no_content()

    def test_account_change_blocks_deferred_read_and_network_errors_become_eio(self):
        self.remote.put("remote", b"private", "root")
        with self.opened("/remote") as fh:
            rt.write(rt.CONFIG, {**self.cfg, "user_id": "new-account"})
            self.check_error(errno.ESTALE, self.fs, "read", "/remote", 5, 0, fh)
        self.no_content()
        rt.write(rt.CONFIG, self.cfg)
        self.drive.info.side_effect = DriveError("offline")
        with self.opened("/remote") as fh:
            self.check_error(errno.EIO, self.fs, "read", "/remote", 5, 0, fh)
        self.drive.close.assert_called()
        self.no_content()


if __name__ == "__main__":
    unittest.main()
