# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Integration tests with an isolated state dir, an in-memory Drive and no desktop services."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from drivedrop import runtime as rt, sync, auth
from tests.test_sync import MemoryDrive
from tests.test_auth import CREDS, SAVED


class TestRuntime(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = base / "private"
        self.enterContext(patch.multiple(rt, STATE=state, CONFIG=state / "account.json",
                                          STATUS=state / "status.json", FOLDER=base / "DriveDrop",
                                          REQUIRE_PUBLISHER=base / "REQUIRE_PUBLISHER",
                                          BUNDLED_CLIENT=base / "desktop-client",
                                          PRIVATE_CLIENT=base / "private.json",
                                          PUBLISHER_CLIENT=base / "publisher.json",
                                          WAKE=state / "request"))
        self.enterContext(patch.object(sync, "SETTLE", 0))
        self.service = self.enterContext(patch.object(rt, "systemctl"))
        self.auth = self.enterContext(patch.object(rt, "auth", wraps=rt.auth))
        self.auth.AuthError = auth.AuthError
        self.auth.CLIENT_ID = auth.CLIENT_ID
        self.auth.load.return_value = SAVED.copy()
        self.auth.refresh.return_value = "fake-access"
        self.auth.authorize.return_value = CREDS.copy()
        self.auth.save.return_value = None
        self.auth.forget.return_value = None
        self.drive = MemoryDrive()
        self.drive.id = "alice"
        self.drive.account = lambda: (self.drive.id, "me@example.com")
        self.drive.ensure_root = lambda: self.drive.root
        self.drive.close = lambda: None
        self.enterContext(patch.object(rt, "Drive", return_value=self.drive))

    def connect(self):
        rt.connect(CREDS, "alice", "me@example.com")
        return rt.read(rt.CONFIG)

    def test_consent_required_and_only_keyring_has_credentials(self):
        data = rt.sign_in(threading.Event())
        self.assertFalse(rt.CONFIG.exists())
        self.assertFalse(rt.FOLDER.exists())
        self.auth.save.assert_not_called()
        rt.connect(*data)
        self.assertTrue(rt.FOLDER.is_dir())
        self.service.assert_called_with("enable", "--now")
        self.assertTrue(rt.WAKE.exists())
        cfg = rt.read(rt.CONFIG)
        self.auth.save.assert_called_with(cfg["key"], CREDS)
        self.assertFalse(cfg["paused"])
        self.assertEqual(rt.CONFIG.stat().st_mode & 0o777, 0o600)
        self.assertEqual(rt.STATE.stat().st_mode & 0o777, 0o700)
        for key in ("refresh_token", "access_token"):
            self.assertNotIn(CREDS[key], json.dumps(cfg))

    def test_local_only_pause_disconnect_and_account_checks(self):
        cfg = self.connect()
        (rt.FOLDER / "test").write_text("keep")
        with self.assertRaises(rt.SetupError):
            rt.connect(CREDS, "bob", "bob@example.com")
        self.drive.id = "bob"
        with self.assertRaises(rt.SetupError):
            rt.sign_in(threading.Event())
        rt.pause()
        self.assertTrue(rt.read(rt.CONFIG)["paused"])
        self.assertEqual(rt.background(), 0)
        self.auth.load.assert_not_called()
        rt.start()
        rt.disconnect()
        self.assertFalse(rt.CONFIG.exists())
        self.auth.forget.assert_called_with(cfg["key"])
        self.service.assert_called_with("disable", "--now")
        self.assertEqual((rt.FOLDER / "test").read_text(), "keep")

    def test_open_session_rechecks_current_account_and_grant_before_writes(self):
        cfg = self.connect()
        with closing(rt.open_session(cfg)) as drive:
            drive.before_write()
            for replacement in ({"key": "another"}, {"user_id": "different"},
                                {"client_id": "changed"}, {"root_id": "other"},
                                {"journal_root_id": "another"}, {"layout": "my-drive"},
                                {"paused": True}, {"browse": True, "edit": True}):
                with self.subTest(fields=list(replacement)):
                    rt.write(rt.CONFIG, {**cfg, **replacement})
                    with self.assertRaises(rt.SetupError):
                        drive.before_write()
            rt.CONFIG.unlink()
            with self.assertRaises(rt.SetupError):
                drive.before_write()

    def test_worker_validates_account_before_transferring_and_recovers(self):
        cfg = self.connect()
        self.drive.id = "different-account"
        (rt.FOLDER / "note").write_text("from this computer")
        self.drive.put("photo.jpg", b"from another computer")
        with closing(rt.Worker(cfg)) as worker:
            self.assertEqual(worker.step(), 30)
            self.assertIn("account changed", rt.read(rt.STATUS)["detail"])
            self.assertFalse((rt.FOLDER / "photo.jpg").exists())
            self.assertEqual(len(self.drive.data), 1)
            self.drive.id = "alice"
            self.assertEqual(worker.step(), 30)
            self.assertEqual(worker.step(), 30)
            self.assertEqual(self.auth.refresh.call_count, 2)
        status = rt.read(rt.STATUS)
        self.assertEqual(status["phase"], "Ready")
        self.assertEqual([s[:2] for s in status["recent"]], [["Downloaded", "photo.jpg"], ["Uploaded", "note"]])
        self.assertEqual((rt.FOLDER / "photo.jpg").read_bytes(), b"from another computer")
        self.assertIn(b"from this computer", self.drive.data.values())

    def test_missing_root_cannot_silently_change_destinations(self):
        cfg = self.connect()
        self.drive.root = "other"
        with self.assertRaises(rt.DriveError):
            self.connect()
        self.assertEqual(rt.read(rt.CONFIG), cfg)
        with closing(rt.Worker(cfg)) as worker:
            worker.step()
            self.assertEqual(rt.read(rt.STATUS)["phase"], "Retrying")
            self.assertFalse(self.drive.data)

    def test_service_start_failure_is_recoverable(self):
        self.service.side_effect = rt.SetupError("test unavailable")
        with self.assertRaises(rt.SetupError):
            self.connect()
        self.assertTrue(rt.read(rt.CONFIG)["paused"])
        self.service.side_effect = None
        rt.start()
        self.assertFalse(rt.read(rt.CONFIG)["paused"])

    def test_root_symlink_rejected_before_saving(self):
        rt.FOLDER.symlink_to(rt.FOLDER.parent)
        with self.assertRaises(rt.SetupError):
            self.connect()
        self.auth.save.assert_not_called()
        self.service.assert_not_called()

    def test_only_preexisting_unconnected_files_prompt(self):
        self.assertFalse(rt.needs_consent())
        rt.FOLDER.mkdir()
        self.assertFalse(rt.needs_consent())
        (rt.FOLDER / "already here.txt").touch()
        self.assertTrue(rt.needs_consent())
        self.connect()
        self.assertFalse(rt.needs_consent())
        rt.disconnect()
        self.assertTrue(rt.needs_consent())

    def test_cancel_before_creating_folder(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(rt.SetupError):
            rt.sign_in(cancel)
        self.assertFalse(rt.FOLDER.exists())
        self.auth.save.assert_not_called()
