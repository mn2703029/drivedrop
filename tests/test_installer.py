# SPDX-License-Identifier: GPL-3.0-or-later
"""Installed desktop client, clean profiles, damage and upgrades. Synthetic grants only."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import tempfile
import threading
import unittest
from unittest.mock import patch

from drivedrop import auth, cloud, personal, runtime as rt
from tests.test_publisher import CLIENT, SCOPE, desktop


class InstalledTests(unittest.TestCase):
    def setUp(self):
        self.base = base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        app = base / "app"
        app.mkdir()
        self.enterContext(patch.multiple(
            rt, STATE=base / "state", CONFIG=base / "state/account.json",
            FOLDER=base / "home/DriveDrop", REQUIRE_PUBLISHER=app / "REQUIRE_PUBLISHER",
            BUNDLED_CLIENT=app / "desktop-client", PRIVATE_CLIENT=base / "home/config/private.json",
            PUBLISHER_CLIENT=base / "etc/legacy.json"))
        rt.REQUIRE_PUBLISHER.write_text("desktop-client\n")
        rt.BUNDLED_CLIENT.write_bytes(desktop())
        rt.BUNDLED_CLIENT.chmod(0o644)
        self.stop = threading.Event()
        self.oauth = self.enterContext(patch.object(personal, "_browser_code", return_value=(
            "fake-authorization", "http://127.0.0.1:10000/")))
        self.post = self.enterContext(patch.object(personal.requests, "post"))
        self.post.return_value.status_code = 200
        self.post.return_value.json.return_value = dict(
            access_token="fake-access", refresh_token="fake-refresh", scope=SCOPE)
        self.api = self.enterContext(patch.object(rt, "Drive"))
        self.api.return_value.account.return_value = ("alice", "alice@example.org")
        self.cli = self.enterContext(patch.object(cloud, "authorize", side_effect=AssertionError))
        self.shared = self.enterContext(patch.object(auth, "authorize", side_effect=AssertionError))

    def connect(self):
        path = rt.publisher_for(rt.read(rt.CONFIG))
        self.assertEqual(path, rt.BUNDLED_CLIENT)
        return rt.sign_in(self.stop, "desktop", path, browse=True)

    def test_first_launch_does_not_read_or_create_private_settings(self):
        with patch.object(personal, "_private_client", side_effect=AssertionError), \
                patch.object(personal, "_read_client", side_effect=AssertionError):
            cred, account, _ = self.connect()
        self.assertEqual(account, "alice")
        self.assertTrue(rt.can_edit(cred))
        self.assertEqual(self.oauth.call_args.args[-1], (SCOPE,))
        self.assertEqual(self.post.call_args.kwargs["data"]["client_secret"], CLIENT["client_secret"])
        self.assertFalse(rt.PRIVATE_CLIENT.parent.exists())
        self.assertFalse(rt.CONFIG.exists())
        self.assertFalse(rt.FOLDER.exists())

    def test_new_install_ignores_stale_file_and_does_not_switch_providers(self):
        rt.PRIVATE_CLIENT.parent.mkdir(parents=True, mode=0o700)
        rt.PRIVATE_CLIENT.write_bytes(b"invalid")
        self.connect()
        for method, path in (("cloud", None), ("rclone", None),
                             ("desktop", rt.PRIVATE_CLIENT), ("desktop", rt.PUBLISHER_CLIENT)):
            with self.assertRaises(rt.SetupError):
                rt.sign_in(self.stop, method, path, browse=True)
        with self.assertRaises(rt.SetupError):
            rt.sign_in(self.stop, "desktop", rt.BUNDLED_CLIENT, browse=False)
        self.assertEqual(self.oauth.call_count, 1)
        self.assertEqual(rt.PRIVATE_CLIENT.read_bytes(), b"invalid")

    def test_bad_package_never_opens_browser_or_requests_a_setup_file(self):
        for data in (b"{}", desktop(project_id="other"), desktop(access_token="redacted"),
                     desktop(token_uri="https://example.com"), desktop(client_secret=""),
                     desktop(client_id="other.apps.googleusercontent.com"), b"x"*65537):
            rt.BUNDLED_CLIENT.write_bytes(data)
            with self.assertRaisesRegex(auth.AuthError, "Reinstall"):
                self.connect()
        rt.BUNDLED_CLIENT.write_bytes(desktop())
        rt.BUNDLED_CLIENT.chmod(0o666)
        with self.assertRaisesRegex(auth.AuthError, "Reinstall"):
            self.connect()
        rt.BUNDLED_CLIENT.unlink()
        with self.assertRaisesRegex(auth.AuthError, "Reinstall"):
            self.connect()
        rt.BUNDLED_CLIENT.symlink_to(rt.REQUIRE_PUBLISHER)
        with self.assertRaisesRegex(auth.AuthError, "Reinstall"):
            self.connect()
        self.oauth.assert_not_called()
        self.post.assert_not_called()

    def test_account_and_client_pinning_during_reconnect(self):
        cfg = dict(client_id=CLIENT["client_id"], browse=True, user_id="alice")
        rt.write(rt.CONFIG, cfg)
        self.connect()
        self.oauth.reset_mock()
        rt.BUNDLED_CLIENT.write_bytes(desktop(client_id="218985830250-new.apps.googleusercontent.com"))
        with self.assertRaisesRegex(auth.AuthError, "original"):
            self.connect()
        self.oauth.assert_not_called()
        rt.PRIVATE_CLIENT.parent.mkdir(parents=True, mode=0o700)
        rt.PRIVATE_CLIENT.write_bytes(desktop())
        rt.PRIVATE_CLIENT.chmod(0o600)
        self.assertEqual(rt.publisher_for(cfg), rt.PRIVATE_CLIENT)
        self.assertEqual(rt.read(rt.CONFIG), cfg)
        for client in (cloud.CLIENT, auth.CLIENT_ID):
            self.assertIsNone(rt.publisher_for(dict(client_id=client, browse=True)))

    def test_no_credentials_in_rejected_client_message(self):
        self.post.return_value.status_code = 401
        self.post.return_value.json.return_value = {"error": "invalid_client", "description": "sensitive"}
        with self.assertRaises(auth.AuthError) as exc:
            self.connect()
        for term in ("sensitive", "JSON", CLIENT["client_secret"]):
            self.assertNotIn(term, str(exc.exception))


class PackagingTests(unittest.TestCase):
    def setUp(self):
        self.mod = runpy.run_path(str(Path(__file__).resolve().parents[1]/"packaging/prepare-client.py"))
        self.extract = self.mod["extract"]
        self.extract.__globals__["RELEASE_CLIENT_SHA256"] = hashlib.sha256(CLIENT["client_id"].encode()).hexdigest()
        self.fake = "GOCSPX-" + "a"*26

    def test_only_desktop_registration_is_staged(self):
        raw = desktop(client_secret=self.fake, redirect_uris=["http://localhost"],
                      token_uri="https://example.org", auth_uri="https://example.org")
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            original = dest / "input"
            original.write_bytes(raw)
            with patch.dict(os.environ, DRIVEDROP_DESKTOP_FILE=str(original)):
                self.mod["prepare"](dest)
                with self.assertRaises(FileExistsError):
                    self.mod["prepare"](dest)
            self.assertEqual(personal.bundled_client(dest / "desktop-client"),
                             dict(client_secret=self.fake, client_id=CLIENT["client_id"]))
            self.assertNotIn(b"example.org", (dest / "desktop-client").read_bytes())
            self.assertEqual(original.read_bytes(), raw)

    def test_wrong_project_web_clients_user_grants_and_duplicates_rejected(self):
        for bad in (b'{"web":{}}', b"{}", b"["*70, b"x"*65537, desktop(client_secret=self.fake, user="me"),
                    desktop(client_secret=self.fake, client_id="218985830250-wrong.apps.googleusercontent.com"),
                    desktop(client_secret=self.fake, project_id="other"), desktop(client_secret="token"),
                    desktop(client_secret=self.fake, refresh_token="no"), desktop(client_secret=self.fake,access_token="no"),
                    b'{"installed":{},'+desktop(client_secret=self.fake)[1:]):
            with self.assertRaises((ValueError, TypeError)):
                self.extract(bad)

    def test_staging_without_an_authorized_file_cannot_build_a_broken_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            target = dest / "input"
            target.write_bytes(desktop(client_secret=self.fake))
            link = dest / "link"
            link.symlink_to(target)
            target.chmod(0o666)
            for path in ("", "input", str(target), str(link)):
                with patch.dict(os.environ, DRIVEDROP_DESKTOP_FILE=path), self.assertRaises((OSError, ValueError)):
                    self.mod["prepare"](dest)
            self.assertFalse((dest / "desktop-client").exists())


class DesktopImports(unittest.TestCase):
    def test_desktop_and_folder_artwork_work_without_a_display(self):
        # Also exercises gir1.2-rsvg-2.0, which a minimal GNOME setup can lack.
        from drivedrop import ui
        self.assertTrue(ui.APP_ID.startswith("org.drivedrop."))
        for kind in ("folder", "page"):
            texture = ui.folder._texture(kind, downloaded=True, synced=True)
            self.assertGreater(texture.get_width(), 0)
            self.assertGreater(texture.get_height(), 0)
