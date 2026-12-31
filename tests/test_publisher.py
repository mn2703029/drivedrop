# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Private Desktop OAuth, from configuration to a renewed My Drive session."""
import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from drivedrop import auth, cloud, personal, runtime as rt, sync


CLIENT = {"client_id": "218985830250-demo.apps.googleusercontent.com",
          "client_secret": "synthetic-client-field", "project_id": "drivedrop-519314"}
SCOPE = "https://www.googleapis.com/auth/drive"


def desktop(**overrides):
    return json.dumps({"installed": {**CLIENT, **overrides}}).encode()


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        state = self.base / "state"
        self.enterContext(patch.multiple(
            rt, STATE=state, CONFIG=state / "account.json", STATUS=state / "status.json",
            WAKE=state / "check-now", FOLDER=self.base / "DriveDrop",
            REQUIRE_PUBLISHER=self.base / "REQUIRE_PUBLISHER",
            PUBLISHER_CLIENT=self.base / "old.json",
            BUNDLED_CLIENT=self.base / "desktop-client",
            PRIVATE_CLIENT=self.base / "private" / "google-desktop.json",
        ))
        rt.REQUIRE_PUBLISHER.touch()
        rt.PUBLISHER_CLIENT.write_bytes(desktop(client_id="old.apps.googleusercontent.com"))
        rt.PRIVATE_CLIENT.parent.mkdir(mode=0o700)
        rt.PRIVATE_CLIENT.write_bytes(desktop())
        rt.PRIVATE_CLIENT.chmod(0o600)
        self.cancel = threading.Event()
        self.cli = self.enterContext(patch.object(cloud, "authorize"))
        self.rclone = self.enterContext(patch.object(auth, "authorize"))
        self.browser = self.enterContext(patch.object(
            personal, "_browser_code", return_value=("fake-code", "http://127.0.0.1:45678/")))
        self.post = self.enterContext(patch.object(personal.requests, "post"))
        self.response = self.post.return_value
        self.response.status_code = 200
        self.response.json.return_value = {
            "access_token": "initial-access", "refresh_token": "fake-refresh", "scope": SCOPE}
        self.keyring = self.enterContext(patch.object(auth, "Secret"))
        self.service = self.enterContext(patch.object(rt, "systemctl"))
        self.drive = self.enterContext(patch.object(rt, "Drive"))
        self.drive.return_value.account.return_value = ("alice", "alice@example.org")
        self.drive.return_value.root_id.return_value = "my-root"

    def sign_in(self):
        path = rt.publisher_for(rt.read(rt.CONFIG))
        return rt.sign_in(self.cancel, "desktop", path, browse=True)

    def test_provision_only_the_expected_registration(self):
        raw = desktop(auth_uri="https://example.org", token_uri="https://example.org",
                      redirect_uris=["http://localhost"])
        self.assertEqual(personal.publisher_fields(raw), CLIENT)
        for bad in (b"{", b'{"web":{}}', b'{"installed":[]}', b" " * 65537,
                    desktop(project_id="test-project"), desktop(client_id="other.apps.googleusercontent.com"),
                    desktop(client_secret=""), desktop(client_secret="two words"),
                    desktop(id_token="fake"), desktop(refresh_token="fake"), desktop(access_token="fake")):
            with self.subTest(bad=bad[:65]), self.assertRaises(auth.AuthError) as err:
                personal.publisher_fields(bad)
            self.assertNotIn(CLIENT["client_secret"], str(err.exception))
        with self.assertRaises(auth.AuthError):
            personal.publisher_fields(raw, provisioned=True)

    def test_private_precedence_and_saved_account_routing(self):
        self.assertEqual(rt.publisher_for({}), rt.PRIVATE_CLIENT)
        self.assertEqual(rt.publisher_for({"client_id": CLIENT["client_id"], "browse": True}),
                         rt.PRIVATE_CLIENT)
        self.assertEqual(rt.publisher_for({"client_id": "old.apps.googleusercontent.com", "browse": True}),
                         rt.PUBLISHER_CLIENT)
        for client in (auth.CLIENT_ID, cloud.CLIENT, CLIENT["client_id"], "personal.apps.googleusercontent.com"):
            self.assertIsNone(rt.publisher_for({"client_id": client}))
        rt.REQUIRE_PUBLISHER.unlink()
        self.assertEqual(rt.publisher_for({}), rt.PRIVATE_CLIENT)
        rt.PRIVATE_CLIENT.unlink()
        self.assertEqual(rt.publisher_for({}), rt.PUBLISHER_CLIENT)
        rt.PUBLISHER_CLIENT.unlink()
        self.assertIsNone(rt.publisher_for({}))

    def test_demo_does_not_fall_back_to_another_registration(self):
        rt.PRIVATE_CLIENT.unlink()
        self.assertEqual(rt.publisher_for({}), rt.PRIVATE_CLIENT)
        with self.assertRaises(auth.AuthError):
            self.sign_in()
        for method, path, browse in (("cloud", None, False), ("rclone", None, False),
                                     ("desktop", rt.PRIVATE_CLIENT, False),
                                     ("desktop", rt.PUBLISHER_CLIENT, True)):
            with self.assertRaises(rt.SetupError):
                rt.sign_in(self.cancel, method, path, browse=browse)
        self.cli.assert_not_called()
        self.rclone.assert_not_called()
        self.browser.assert_not_called()
        self.post.assert_not_called()

    def test_private_file_and_directory_checks_before_browser(self):
        path = rt.PRIVATE_CLIENT
        path.chmod(0o644)
        with self.assertRaises(auth.AuthError):
            self.sign_in()
        path.chmod(0o600)
        path.parent.chmod(0o755)
        with self.assertRaises(auth.AuthError):
            self.sign_in()
        path.parent.chmod(0o700)
        copy = self.base / "copy"
        copy.hardlink_to(path)
        with self.assertRaises(auth.AuthError):
            self.sign_in()
        path.unlink()
        path.symlink_to(copy)
        with self.assertRaises(auth.AuthError):
            self.sign_in()
        path.unlink()
        os.mkfifo(path, mode=0o600)
        with self.assertRaises(auth.AuthError):
            self.sign_in()
        path.unlink()
        path.write_bytes(desktop(refresh_token="fake"))
        path.chmod(0o600)
        with self.assertRaises(auth.AuthError):
            self.sign_in()
        self.browser.assert_not_called()
        self.post.assert_not_called()

    def test_keyring_renewal_uses_original_desktop_registration_and_my_drive(self):
        result = self.sign_in()
        self.assertFalse(rt.CONFIG.exists())
        self.keyring.password_store_sync.assert_not_called()
        data = self.post.call_args.kwargs["data"]
        digest = hashlib.sha256(data["code_verifier"].encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
        self.browser.assert_called_once_with(CLIENT["client_id"], challenge, self.cancel, (SCOPE,))
        self.assertEqual(data["client_secret"], CLIENT["client_secret"])
        self.assertEqual(data["client_id"], CLIENT["client_id"])
        self.assertNotIn("project_id", data)
        self.assertFalse(self.post.call_args.kwargs["allow_redirects"])
        rt.connect(*result)
        cfg = rt.read(rt.CONFIG)
        self.assertTrue(rt.my_drive(cfg))
        self.assertEqual(cfg["root_id"], "my-root")
        self.drive.return_value.ensure_root.assert_not_called()
        self.service.assert_called_with("enable", "--now")
        saved = self.keyring.password_store_sync.call_args.args[4]
        self.assertNotIn("initial-access", saved)
        for value in ("fake-refresh", CLIENT["client_secret"], "initial-access"):
            self.assertNotIn(value, rt.CONFIG.read_text())
        self.keyring.password_lookup_sync.return_value = saved
        rt.PRIVATE_CLIENT.unlink()
        self.response.json.return_value = {"access_token": "new-access", "scope": SCOPE}
        with closing(rt.open_session(cfg)):
            self.assertEqual(self.drive.call_args.args[0], "new-access")
            self.assertEqual(self.post.call_args.kwargs["data"], {
                "client_id": CLIENT["client_id"], "client_secret": CLIENT["client_secret"],
                "grant_type": "refresh_token", "refresh_token": "fake-refresh"})
        self.assertEqual(self.post.call_count, 2)
        self.cli.assert_not_called()
        self.rclone.assert_not_called()

    def test_reconnection_checks_client_before_browser_and_user_before_save(self):
        cfg = {"user_id": "bob", "client_id": CLIENT["client_id"], "browse": True, "edit": True}
        rt.write(rt.CONFIG, cfg)
        rt.PRIVATE_CLIENT.write_bytes(desktop(client_id=CLIENT["client_id"].replace("demo", "other")))
        with self.assertRaisesRegex(auth.AuthError, "original"):
            self.sign_in()
        self.browser.assert_not_called()
        rt.PRIVATE_CLIENT.write_bytes(desktop())
        with self.assertRaisesRegex(rt.SetupError, "same Google account"):
            self.sign_in()
        self.assertEqual(rt.read(rt.CONFIG), cfg)
        self.keyring.password_store_sync.assert_not_called()
        self.service.assert_not_called()

    def test_insufficient_scope_or_missing_background_grant_cannot_connect(self):
        for response in ({"scope": SCOPE + ".file", "refresh_token": "fake"},
                         {"scope": SCOPE}, {"refresh_token": "fake"}):
            self.response.json.return_value = {**response, "access_token": "fake"}
            with self.assertRaises(auth.AuthError):
                self.sign_in()
        self.drive.assert_not_called()
        self.keyring.password_store_sync.assert_not_called()
        self.assertFalse(rt.CONFIG.exists())

    def test_demo_first_use_and_reconnect_with_existing_files(self):
        with patch.object(rt, "REHEARSAL", True):
            rt.FOLDER.mkdir()
            file = rt.FOLDER / "notes.txt"
            file.write_bytes(b"keep")
            rt.connect(*self.sign_in())
            first = rt.read(rt.CONFIG)
            rt.disconnect()
            self.assertEqual(rt.read(rt.STATE / "demo-folder.json"),
                             {"journal": rt.journal_path(first).name})
            self.assertFalse(rt.CONFIG.exists())
            (rt.FOLDER / "new.txt").touch()
            rt.connect(*self.sign_in())
            self.assertEqual(rt.journal_path(first), rt.journal_path(rt.read(rt.CONFIG)))
            self.assertEqual(file.read_bytes(), b"keep")
            self.service.assert_called_with("enable", "--now")

    def test_populated_demo_rejects_account_or_root_switch_before_saving(self):
        with patch.object(rt, "REHEARSAL", True):
            rt.connect(*self.sign_in())
            (rt.FOLDER / "private").write_bytes(b"keep")
            rt.disconnect()
            self.service.reset_mock()
            self.keyring.reset_mock()
            for uid, root in (("bob", "my-root"), ("alice", "other-root")):
                self.drive.return_value.account.return_value = (uid, "user@example.org")
                self.drive.return_value.root_id.return_value = root
                with self.assertRaisesRegex(rt.SetupError, "previously used"):
                    rt.connect(*self.sign_in())
            self.keyring.password_store_sync.assert_not_called()
            self.service.assert_not_called()
            self.assertFalse(rt.CONFIG.exists())
            self.assertEqual((rt.FOLDER / "private").read_bytes(), b"keep")

    def test_existing_demo_journal_recognizes_account_without_previous_marker(self):
        with patch.object(rt, "REHEARSAL", True):
            rt.FOLDER.mkdir()
            (rt.FOLDER / "notes").write_bytes(b"keep")
            rt.STATE.mkdir()
            original = rt.journal_path(dict(user_id="alice", client_id=CLIENT["client_id"], root_id="my-root"))
            with closing(sync.Journal(original)) as history:
                history.db.execute("INSERT INTO local VALUES ('notes','verified','saved')")
            credentials, uid, email = self.sign_in()
            with self.assertRaisesRegex(rt.SetupError, "previously used"):
                rt.connect(credentials, "bob", email)
            self.keyring.password_store_sync.assert_not_called()
            rt.connect(credentials, uid, email)
            self.assertEqual(rt.journal_path(rt.read(rt.CONFIG)), original)
            with closing(sync.Journal(original)) as history:
                self.assertEqual(history.local("notes"), ("verified", "saved"))

    def test_demo_rejects_existing_mount_and_link(self):
        with patch.object(rt, "REHEARSAL", True):
            result = self.sign_in()
            with patch.object(Path, "is_mount", return_value=True), self.assertRaisesRegex(rt.SetupError, "mounted"):
                rt.connect(*result)
            rt.FOLDER.symlink_to(self.base)
            with self.assertRaises(rt.SetupError):
                rt.connect(*result)
            self.keyring.password_store_sync.assert_not_called()
            self.service.assert_not_called()
