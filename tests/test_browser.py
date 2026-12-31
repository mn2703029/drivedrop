# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""On-demand browsing with a private temporary home and an in-memory Google Drive."""
from contextlib import closing
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from drivedrop import browser, marker, runtime as rt, sync
from drivedrop.drive import Drive, DriveError, FOLDER, ItemError
from tests.test_sync import MemoryDrive


class BrowserTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        state = self.home / "state"
        self.enterContext(patch.multiple(rt, STATE=state, CONFIG=state / "account.json",
                                          STATUS=state / "status.json", WAKE=state / "request",
                                          FOLDER=self.home / "DriveDrop"))
        self.enterContext(patch.object(sync, "SETTLE", 0))
        self.enterContext(patch.object(rt, "systemctl"))
        self.remote = MemoryDrive()
        self.cfg = dict(key="key", client_id=rt.cloud.CLIENT, user_id="alice",
                        root_id=self.remote.root, email="me@example.com", paused=False)
        rt.write(rt.CONFIG, self.cfg)
        rt.FOLDER.mkdir()
        self.drive = Mock(spec=Drive)
        self.drive.account.return_value = ("alice", self.cfg["email"])
        self.drive.info.side_effect = lambda ident: self.remote.meta[ident].copy()
        self.drive.browse.side_effect = self.browse
        self.drive.download.side_effect = self.remote.download
        self.drive.upload.side_effect = self.remote.upload
        self.drive.snapshot.side_effect = self.remote.snapshot
        self.drive.mkdir.side_effect = self.remote.mkdir
        self.enterContext(patch.object(rt, "Drive", return_value=self.drive))
        self.load = self.enterContext(patch.object(rt.auth, "load", return_value=self.cfg.copy()))
        self.enterContext(patch.object(rt.auth, "refresh", return_value="fake"))
        self.enterContext(patch.object(rt.auth, "forget"))
        self.window = self.enterContext(closing(browser.Browser(self.cfg)))
        self.cache = browser.downloads(self.cfg)

    def browse(self, parent, drive_id=None):
        return [item.copy() for item in self.remote.meta.values()
                if parent in item.get("parents", [])]

    def files(self):
        return self.window.listing(self.remote.root)

    def native(self, name="Notes", kind="document"):
        item = self.remote.mkdir(self.remote.root, name)
        item.update(mimeType=browser.GOOGLE + kind, version="1")
        self.remote.meta[item["id"]] = item
        return item

    def assert_no_bytes(self):
        self.drive.download.assert_not_called()
        self.drive.export.assert_not_called()
        self.assertFalse(self.cache.exists())

    def test_listing_and_folder_navigation_fetch_only_metadata(self):
        self.remote.put("alpha.txt", b"data")
        self.remote.put("Beta.txt", b"other")
        self.native()
        folder = self.remote.mkdir(self.remote.root, "Zoo")
        self.remote.put("inside", b"hello", parent=folder["id"])
        root, = self.window.listing()
        self.assertTrue(root.folder)
        entries = self.window.listing(self.window.open(root).item["id"])
        self.assertEqual([e.name for e in entries], ["Zoo", "alpha.txt", "Beta.txt", "Notes"])
        self.assertTrue(all(e.local is None and not e.synced for e in entries))
        self.window.listing("shared")
        self.window.listing("drives")
        inner, = self.window.listing(folder["id"], drive_id="team")
        self.assertEqual(inner.name, "inside")
        self.drive.browse.assert_called_with(folder["id"], "team")
        self.drive.info.assert_not_called()
        self.drive.snapshot.assert_not_called()
        self.drive.upload.assert_not_called()
        self.assert_no_bytes()
        self.assertEqual(list(rt.FOLDER.iterdir()), [])

    def test_reuse_verified_download_across_sessions_and_recheck_remote(self):
        ident = self.remote.put("budget.csv", b"column")
        self.remote.put("unused", b"other")
        selected = self.files()[0]
        report = Mock()
        saved = self.window.open(selected, report)
        report.assert_called_with(6, 6)
        self.assertTrue(saved.downloaded and saved.synced)
        self.assertEqual(saved.local, self.cache / "budget.csv")
        self.assertEqual(saved.local.read_bytes(), b"column")
        self.assertEqual(stat.S_IMODE(saved.local.stat().st_mode), 0o600)
        self.assertFalse(saved.local.is_relative_to(rt.FOLDER))
        self.window.close()
        self.assertEqual(self.files()[0], saved)
        self.assertEqual(self.window.open(selected).local, saved.local)
        self.drive.download.assert_called_once()
        # A still-visible entry can have gone stale since the last listing.
        self.remote.edit(ident, b"new column")
        newest = self.window.open(saved)
        self.assertNotEqual(newest.local, saved.local)
        self.assertEqual(newest.local.read_bytes(), b"new column")
        self.assertEqual(saved.local.read_bytes(), b"column")
        self.assertEqual(self.drive.download.call_count, 2)
        self.assertEqual(self.files()[0], newest)

    def test_local_edit_deletion_and_offline_copy(self):
        self.remote.put("note.txt", b"original")
        saved = self.window.open(self.files()[0])
        self.drive.browse.side_effect = DriveError("offline")
        with self.assertRaises(DriveError):
            self.files()
        self.assertEqual(saved.local.read_bytes(), b"original")
        with closing(sync.Journal(rt.journal_path(self.cfg))) as journal:
            self.assertEqual(browser.entry_for(journal, self.cfg, saved.item), saved)
        self.drive.browse.side_effect = self.browse
        saved.local.write_bytes(b"my local edits")
        edited, = self.files()
        self.assertFalse(edited.synced)
        self.assertEqual(edited.local, saved.local)
        replacement = self.window.open(edited)
        self.assertEqual(saved.local.read_bytes(), b"my local edits")
        self.assertEqual(replacement.local.read_bytes(), b"original")
        replacement.local.unlink()
        self.assertIsNone(self.files()[0].local)
        self.assertEqual(self.window.open(edited).local.read_bytes(), b"original")
        self.drive.upload.assert_not_called()

    def test_duplicate_names_and_empty_files_are_kept_by_id(self):
        ids = [self.remote.put("duplicate.txt", data) for data in (b"one", b"two", b"")]
        saved = [self.window.open(e) for e in self.files()]
        self.assertEqual(len({e.local for e in saved}), 3)
        self.assertEqual({e.item["id"]: e.local.read_bytes() for e in saved},
                         dict(zip(ids, (b"one", b"two", b""))))
        for e in self.files():
            self.assertTrue(e.synced)
            self.assertEqual(self.window.open(e).local, e.local)
        self.assertEqual(self.drive.download.call_count, 3)

    def test_native_documents_export_once_per_version(self):
        self.drive.export.side_effect = lambda ident, mime, stream: stream.write(b"exported")
        for kind, suffix, mime in (
            ("document", ".docx", browser.OFFICE + "wordprocessingml.document"),
            ("spreadsheet", ".xlsx", browser.OFFICE + "spreadsheetml.sheet"),
            ("presentation", ".pptx", browser.OFFICE + "presentationml.presentation"),
            ("drawing", ".pdf", "application/pdf"),
        ):
            with self.subTest(kind=kind):
                item = self.native("Report", kind)
                saved = self.window.open(browser.Entry(item.copy()))
                self.assertEqual(self.drive.export.call_args.args[:2], (item["id"], mime))
                self.assertEqual(saved.local.name, "Report" + suffix)
                self.assertEqual(saved.local.read_bytes(), b"exported")
                self.assertTrue(saved.synced)
                self.assertEqual(self.window.open(saved).local, saved.local)
        self.assertEqual(self.drive.export.call_count, 4)
        self.drive.download.assert_not_called()

    def test_changed_export_is_never_published(self):
        item = self.native()

        def change(ident, mime, stream):
            stream.write(b"in progress")
            self.remote.meta[ident]["version"] = "2"

        self.drive.export.side_effect = change
        with self.assertRaisesRegex(ItemError, "changed"):
            self.window.open(browser.Entry(item.copy()))
        self.assertEqual(list(self.cache.iterdir()), [])
        self.assertIsNone(self.files()[0].local)

    def test_shortcuts_use_target_and_do_not_duplicate_downloads(self):
        target = self.remote.put("real.txt", b"data")
        link = self.native("Alias", "shortcut")
        link["shortcutDetails"] = {"targetId": target, "targetMimeType": "text/plain"}
        linked, actual = self.files()
        self.assertEqual(self.window.open(linked).local, self.window.open(actual).local)
        self.drive.download.assert_called_once()
        self.assertEqual(self.drive.download.call_args.args[0], target)
        link["shortcutDetails"] = {"targetId": self.remote.root, "targetMimeType": FOLDER}
        folder_link = self.files()[0]
        self.assertTrue(folder_link.folder)
        self.assertEqual(self.window.open(folder_link).item["id"], self.remote.root)
        link.pop("shortcutDetails")
        with self.assertRaisesRegex(ItemError, "broken"):
            self.window.open(browser.Entry(link))

    def test_unavailable_and_non_exportable_files_have_no_local_path(self):
        restricted = self.remote.put("restricted", b"data")
        self.remote.meta[restricted]["capabilities"] = {"canDownload": False}
        self.native("Online form", "form")
        for entry in self.files():
            self.assertIsNone(self.window.open(entry).local)
        self.assert_no_bytes()

    def test_interrupted_incomplete_or_corrupt_download_leaves_no_copy(self):
        self.remote.put("letter", b"right")
        entry, = self.files()

        def interrupted(ident, stream):
            stream.write(b"ri")
            raise DriveError("offline")

        for download, error in ((interrupted, "offline"),
                                (lambda ident, stream: stream.write(b"ri"), "incomplete"),
                                (lambda ident, stream: stream.write(b"wrong"), "differ")):
            with self.subTest(error=error):
                self.drive.download.side_effect = download
                with self.assertRaisesRegex(DriveError, error):
                    self.window.open(entry)
                self.assertEqual(list(self.cache.iterdir()), [])
                self.assertIsNone(self.files()[0].local)
        self.drive.download.side_effect = self.remote.download
        self.assertEqual(self.window.open(entry).local.read_bytes(), b"right")

    def test_cancel_or_change_account_during_transfer(self):
        self.remote.put("file", b"payload")
        entry, = self.files()
        cancel = threading.Event()
        with self.assertRaisesRegex(ItemError, "canceled"):
            self.window.open(entry, report=lambda *_: cancel.set(), cancel=cancel)
        self.assertEqual(list(self.cache.iterdir()), [])
        other = dict(self.cfg, user_id="bob", key="new-key")
        self.assertNotEqual(self.cache, browser.downloads(other))
        with self.assertRaisesRegex(ItemError, "account changed"):
            self.window.open(entry, report=lambda *_: rt.write(rt.CONFIG, other))
        self.assertEqual(list(self.cache.iterdir()), [])
        self.assertFalse(browser.downloads(other).exists())
        with self.assertRaises(rt.SetupError):
            self.files()

    def test_unsafe_names_and_existing_links_never_escape_downloads(self):
        hostile = "../bad/\u202efolder\\name\n" + "界" * 120 + ".txt"
        self.remote.put(hostile, b"valid")
        entry, = self.files()
        self.assertNotIn("\u202e", entry.name)
        self.assertNotIn("\n", entry.name)
        saved = self.window.open(entry)
        self.assertEqual(saved.local.parent, self.cache)
        self.assertTrue(saved.local.name.endswith(".txt"))
        self.assertLessEqual(len(saved.local.name.encode()), 255)
        saved.local.unlink()
        outside = self.home / "outside"
        outside.write_bytes(b"private")
        saved.local.symlink_to(outside)
        self.assertIsNone(self.files()[0].local)
        self.assertEqual(self.window.open(entry).local.read_bytes(), b"valid")
        self.assertEqual(outside.read_bytes(), b"private")

    def test_downloads_symlink_cannot_reenter_upload_folder(self):
        (self.home / "Downloads").symlink_to(rt.FOLDER)
        self.remote.put("private", b"data")
        with self.assertRaises(ItemError):
            self.window.open(self.files()[0])
        self.assertEqual(list(rt.FOLDER.iterdir()), [])
        self.assert_no_bytes()

    def test_not_enough_disk_space_prevents_transfer(self):
        self.remote.put("large", b"data")
        item, = self.files()
        with patch.object(browser.shutil, "disk_usage", return_value=Mock(free=1)):
            with self.assertRaisesRegex(ItemError, "space"):
                self.window.open(item)
        self.drive.download.assert_not_called()
        self.assertEqual(list(self.cache.iterdir()), [])
        self.assertIsNone(self.files()[0].local)

    def test_invalid_cache_records_cannot_point_outside_the_account(self):
        ident = self.remote.put("file.txt", b"data")
        item = self.remote.meta[ident]
        external = self.home / "outside"
        external.write_bytes(b"data")
        browser.ensure_downloads(self.cfg)
        with closing(sync.Journal(rt.journal_path(self.cfg))) as journal:
            for path in (str(external), "../../../outside"):
                journal.remember_copy(ident, path, sync.signature(external.stat()),
                                      browser.revision(item), True)
                self.assertIsNone(browser.entry_for(journal, self.cfg, item).local)
        saved = self.window.open(browser.Entry(item))
        self.assertEqual(saved.local, self.cache / "file.txt")
        self.drive.download.assert_called_once()

    def test_limited_or_mismatched_grants_cannot_browse(self):
        limited = dict(self.cfg, client_id="personal", browse=False)
        with self.assertRaises(rt.SetupError):
            browser.Browser(limited).listing()
        self.load.assert_not_called()
        self.load.return_value = limited
        with self.assertRaises(rt.SetupError):
            browser.Browser(dict(limited, browse=True)).listing()
        self.drive.browse.assert_not_called()
        self.assert_no_bytes()

    def test_session_rechecks_permissions_even_when_connection_key_stays_the_same(self):
        self.cfg.update(client_id="personal", browse=True)
        self.load.return_value = self.cfg.copy()
        rt.write(rt.CONFIG, self.cfg)
        self.files()
        rt.write(rt.CONFIG, dict(self.cfg, browse=False))
        with self.assertRaises(rt.SetupError):
            self.files()
        self.drive.browse.assert_called_once()
        self.assert_no_bytes()

    def test_cloud_worker_uploads_only_user_data_and_reuses_it_locally(self):
        self.remote.put("from another machine", b"keep remote")
        local = rt.FOLDER / "report"
        local.write_bytes(b"my bytes")
        with closing(rt.Worker(self.cfg)) as worker:
            worker.step()
            worker.step()
        self.assertEqual(rt.read(rt.STATUS)["phase"], "Ready")
        self.assertFalse(marker.is_marker(rt.FOLDER))
        self.assertCountEqual(rt.FOLDER.iterdir(), [local])
        self.drive.upload.assert_called_once()
        self.assertEqual(self.drive.upload.call_args.args[1], "report")
        self.drive.browse.assert_not_called()
        remote, uploaded = self.files()
        self.assertFalse(remote.synced)
        self.assertTrue(uploaded.synced)
        self.assertFalse(uploaded.downloaded)
        self.assertEqual(self.window.open(uploaded).local, local)
        self.assert_no_bytes()
        self.window.open(remote)
        with closing(rt.Worker(self.cfg)) as worker:
            worker.step()
        self.drive.upload.assert_called_once()
        self.drive.download.assert_called_once()
        self.assertFalse((rt.FOLDER / remote.name).exists())

    def test_upgrading_limited_desktop_grant_preserves_existing_copies(self):
        self.cfg.update(client_id="personal", browse=False)
        self.load.return_value = self.cfg.copy()
        rt.write(rt.CONFIG, self.cfg)
        self.remote.put("first", b"before upgrade")
        with closing(rt.Worker(self.cfg)) as worker:
            worker.step()
        self.assertFalse(marker.is_marker(rt.FOLDER))
        self.assertEqual((rt.FOLDER / "first").read_bytes(), b"before upgrade")
        # Model an older database without the browser's copy index.
        with closing(sync.Journal(rt.journal_path(self.cfg))) as journal:
            journal.db.execute("DROP TABLE copies")
        self.cfg["browse"] = True
        self.load.return_value = self.cfg.copy()
        rt.write(rt.CONFIG, self.cfg)
        self.remote.put("second", b"after upgrade")
        with closing(rt.Worker(self.cfg)) as worker:
            worker.step()
        self.assertFalse(marker.is_marker(rt.FOLDER))
        first, second = self.files()
        self.assertTrue(first.synced)
        self.assertEqual(self.window.open(first).local, rt.FOLDER / "first")
        self.assertIsNone(second.local)
        self.assertFalse((rt.FOLDER / "second").exists())
        self.drive.download.assert_called_once()

    def test_marker_does_not_trigger_consent_or_replace_user_files(self):
        rt.CONFIG.unlink()
        self.assertTrue(marker.ensure(rt.FOLDER))
        self.assertFalse(rt.needs_consent())
        marker_path = rt.FOLDER / marker.NAME
        marker_path.write_text("user file")
        self.assertTrue(rt.needs_consent())
        rt.write(rt.CONFIG, self.cfg)
        with closing(rt.Worker(self.cfg)) as worker:
            worker.step()
        self.assertFalse(marker.is_marker(rt.FOLDER))
        self.assertEqual(list(self.remote.data.values()), [b"user file"])
        rt.disconnect()
        self.assertEqual(marker_path.read_text(), "user file")

    def test_disconnect_removes_only_owned_marker(self):
        with closing(rt.Worker(self.cfg)) as worker:
            worker.step()
        self.assertFalse(marker.is_marker(rt.FOLDER))
        marker.ensure(rt.FOLDER)
        note = rt.FOLDER / "note"
        note.write_text("keep")
        rt.disconnect()
        self.assertFalse((rt.FOLDER / marker.NAME).exists())
        self.assertEqual(note.read_text(), "keep")
