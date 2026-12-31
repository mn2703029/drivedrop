# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline tests with a fake rclone subprocess, Google HTTP endpoint and keyring."""

import configparser
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from drivedrop import auth


SAVED = {"client_id": "rclone-drive-file", "refresh_token": "fake-refresh"}
CREDS = {**SAVED, "access_token": "fake-access"}
OLD = {"client_id": "test.apps.googleusercontent.com",
       "client_secret": "fake-client-secret", "refresh_token": "fake-refresh"}
FILE = "https://www.googleapis.com/auth/drive.file"
READ = "https://www.googleapis.com/auth/drive.readonly"
DRIVE = "https://www.googleapis.com/auth/drive"
KEY = "254c735d-49d3-42df-b0de-c2b8ac54b1d5"
TOKEN = {"access_token": "fake-access", "refresh_token": "fake-refresh", "token_type": "Bearer"}
RESULT = ("[drivedrop]\ntype = drive\nscope = drive.file\n"
          "auth_url = https://accounts.google.com/o/oauth2/v2/auth?prompt=consent%20select_account\n"
          "token = " + json.dumps(TOKEN) + "\nteam_drive =\n")


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.runtime = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "XDG_RUNTIME_DIR": str(self.runtime), "RCLONE_CONFIG": "/not-our-config",
            "RCLONE_DRIVE_SCOPE": "drive", "RCLONE_CONFIG_DRIVEDROP_TOKEN": "other-account",
            "RCLONE_LOG_FILE": "/not-our-log", "RCLONE_DRIVE_AUTH_URL": "https://invalid.invalid",
        }))
        self.secret = self.enterContext(patch.object(auth, "Secret"))
        self.post = self.enterContext(patch.object(auth.requests, "post"))
        self.popen = self.enterContext(patch.object(auth.subprocess, "Popen"))
        self.child = Mock()
        self.child.poll.return_value = 0
        self.child.wait.return_value = 0
        self.cancel = threading.Event()
        self.output = RESULT
        self.popen.side_effect = self.fake_rclone

    def fake_rclone(self, cmd, **options):
        self.assertEqual(cmd[:2], ["/usr/bin/rclone", "--config"])
        config = Path(cmd[2])
        self.assertEqual(config.parent.parent, self.runtime)
        self.assertEqual(stat.S_IMODE(config.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
        self.assertEqual(options["cwd"], config.parent)
        self.assertFalse(any(k.startswith("RCLONE_") for k in options["env"]))
        self.assertNotIn(SAVED["refresh_token"], str(cmd) + str(options["env"]))
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(options[stream], subprocess.DEVNULL)
        self.args = cmd[3:]
        self.before = config.read_text()
        if self.output is not None:
            config.write_text(self.output)
        # Simulate an extra file created by rclone during an atomic rewrite.
        (config.parent / "rclone.conf.old").write_text("fake-refresh")
        return self.child

    def tearDown(self):
        self.assertEqual(list(self.runtime.iterdir()), [])

    def test_sign_in_uses_private_config_and_browser_with_file_scope(self):
        self.assertEqual(auth.authorize(self.cancel), CREDS)
        self.assertEqual(self.before, "")
        self.assertEqual(self.args[:4], ["config", "create", "drivedrop", "drive"])
        self.assertIn("--no-output", self.args)
        options = dict(arg.split("=", 1) for arg in self.args[4:] if "=" in arg)
        url = urlsplit(options.pop("auth_url"))
        self.assertEqual((url.scheme, url.netloc, url.path),
                         ("https", "accounts.google.com", "/o/oauth2/v2/auth"))
        self.assertEqual(parse_qs(url.query), {"prompt": ["consent select_account"]})
        self.assertEqual(options, {
            "scope": "drive.file", "config_shared_client_id": "true",
            "config_is_local": "true", "config_change_team_drive": "false",
        })
        self.child.terminate.assert_not_called()
        self.post.assert_not_called()
        self.secret.password_store_sync.assert_not_called()

    def test_refresh_uses_implicit_expired_token_and_read_only_probe(self):
        self.assertEqual(auth.refresh(CREDS), "fake-access")
        self.assertEqual(self.args, ["about", "drivedrop:", "--json"])
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(self.before)
        section = parser["drivedrop"]
        self.assertEqual(section["type"], "drive")
        self.assertEqual(section["scope"], "drive.file")
        self.assertNotIn("client_secret", section)
        token = json.loads(section["token"])
        self.assertEqual(token["expiry"], "2000-01-01T00:00:00Z")
        self.assertEqual(token["access_token"], "expired")
        self.assertEqual(token["refresh_token"], SAVED["refresh_token"])
        self.post.assert_not_called()

    def test_refresh_never_returns_placeholder(self):
        self.output = None
        with self.assertRaises(auth.AuthError):
            auth.refresh(SAVED)

    def test_incomplete_or_wrong_remote_fails_closed(self):
        for output in (
            "", "sensitive malformed config", RESULT.replace("drivedrop", "someone-else"),
            RESULT.replace("drive.file", "drive"), RESULT.replace("type = drive", "type = s3"),
            RESULT + "client_id = other\n", RESULT.replace("refresh_token", "wrong"),
            RESULT.replace("fake-access", ""), RESULT.replace(json.dumps(TOKEN), "null"),
            RESULT.replace(json.dumps(TOKEN), "sensitive malformed json"),
        ):
            with self.subTest(output=output):
                self.output = output
                with self.assertRaises(auth.AuthError) as err:
                    auth.authorize(self.cancel)
                self.assertNotIn("sensitive", str(err.exception))
                self.assertNotIn("fake-refresh", str(err.exception))
                self.assertEqual(list(self.runtime.iterdir()), [])

    def test_missing_rclone_and_failed_process(self):
        self.popen.side_effect = FileNotFoundError("sensitive")
        with self.assertRaisesRegex(auth.AuthError, "rclone") as err:
            auth.authorize(self.cancel)
        self.assertNotIn("sensitive", str(err.exception))
        self.popen.side_effect = self.fake_rclone
        self.child.wait.return_value = 1
        with self.assertRaisesRegex(auth.AuthError, "failed"):
            auth.authorize(self.cancel)
        with self.assertRaisesRegex(auth.AuthError, "refresh"):
            auth.refresh(SAVED)

    def test_cancellation_before_and_during_sign_in(self):
        self.cancel.set()
        with self.assertRaisesRegex(auth.AuthError, "canceled"):
            auth.authorize(self.cancel)
        self.popen.assert_not_called()
        self.cancel.clear()

        def wait(timeout):
            if not self.cancel.is_set():
                self.cancel.set()
                raise subprocess.TimeoutExpired("fake", timeout)
            return -15

        self.child.wait.side_effect = wait
        self.child.poll.return_value = None
        with self.assertRaisesRegex(auth.AuthError, "canceled"):
            auth.authorize(self.cancel)
        self.child.terminate.assert_called_once()
        self.child.kill.assert_not_called()
        self.assertEqual(self.child.wait.call_count, 2)

    def test_timeout_kills_and_reaps_unresponsive_helper(self):
        self.child.poll.return_value = None
        self.child.wait.side_effect = [subprocess.TimeoutExpired("fake", 2), -9]
        with patch.object(auth, "_REFRESH_WAIT", 0), self.assertRaisesRegex(auth.AuthError, "timed out"):
            auth.refresh(SAVED)
        self.child.terminate.assert_called_once()
        self.child.kill.assert_called_once()
        self.child.wait.assert_called_with()

    def test_no_fallback_to_unprotected_directory(self):
        for value in ("", "relative", str(self.runtime / "missing")):
            with patch.dict(os.environ, XDG_RUNTIME_DIR=value), self.assertRaises(auth.AuthError):
                auth.authorize(self.cancel)
        self.runtime.chmod(0o755)
        with self.assertRaises(auth.AuthError):
            auth.refresh(SAVED)
        self.popen.assert_not_called()

    def test_keyring_keeps_refresh_only_and_forgets_idempotently(self):
        auth.save(KEY, {**CREDS, "client_secret": "discard-me"})
        args = self.secret.password_store_sync.call_args.args
        self.assertEqual(args[1], {"connection": KEY})
        self.assertEqual(json.loads(args[4]), SAVED)
        self.secret.password_lookup_sync.return_value = args[4]
        self.assertEqual(auth.load(KEY), SAVED)
        auth.forget(KEY)
        self.secret.password_clear_sync.assert_called_once_with(auth._SCHEMA, {"connection": KEY}, None)
        self.secret.password_lookup_sync.return_value = None
        auth.forget(KEY)
        self.secret.password_clear_sync.assert_called_once()

    def test_keyring_failures(self):
        self.secret.password_store_sync.return_value = False
        with self.assertRaisesRegex(auth.AuthError, "keyring"):
            auth.save(KEY, CREDS)
        for raw in (None, "{", "{}", "null", json.dumps({**SAVED, "client_id": "unknown"}),
                    json.dumps({**SAVED, "refresh_token": "unsafe\nvalue"})):
            self.secret.password_lookup_sync.return_value = raw
            with self.assertRaises(auth.AuthError):
                auth.load(KEY)
        self.secret.password_lookup_sync.side_effect = auth.GLib.Error("sensitive")
        with self.assertRaisesRegex(auth.AuthError, "keyring") as err:
            auth.load(KEY)
        self.assertNotIn("sensitive", str(err.exception))

    def test_token_exchange_avoids_unrelated_netrc_login(self):
        from requests import Request, Session
        with Session() as session, patch("requests.sessions.get_netrc_auth",
                                          return_value=("other", "unrelated")) as lookup:
            req = Request("POST", "https://oauth2.googleapis.com/token", auth=auth.oauth_request)
            self.assertNotIn("Authorization", session.prepare_request(req).headers)
            lookup.assert_not_called()

    def test_existing_legacy_connection_can_still_refresh(self):
        self.secret.password_lookup_sync.return_value = json.dumps(OLD)
        saved = auth.load(KEY)
        self.assertEqual(saved, OLD)
        response = self.post.return_value
        response.status_code = 200
        response.json.return_value = {"access_token": "new"}
        self.assertEqual(auth.refresh(saved), "new")
        self.post.assert_called_once_with(
            "https://oauth2.googleapis.com/token", data={**OLD, "grant_type": "refresh_token"},
            timeout=(6, 20), allow_redirects=False, auth=auth.oauth_request,
        )
        self.popen.assert_not_called()

    def test_read_only_publisher_keeps_old_grant_in_either_scope_order(self):
        chosen = {**OLD, "browse": True}
        auth.save(KEY, {**chosen, "access_token": "temporary"})
        raw = self.secret.password_store_sync.call_args.args[4]
        self.assertEqual(json.loads(raw), chosen)
        self.secret.password_lookup_sync.return_value = raw
        saved = auth.load(KEY)
        self.assertEqual(saved, chosen)
        self.post.return_value.status_code = 200
        for scope in (f"{READ} {FILE}", f"{FILE} {READ}"):
            self.post.return_value.json.return_value = {"access_token": "fresh", "scope": scope}
            self.assertEqual(auth.refresh(saved), "fresh")
            self.assertEqual(self.post.call_args.kwargs["data"], {**OLD, "grant_type": "refresh_token"})
            self.assertEqual(saved, chosen)
        self.popen.assert_not_called()

    def test_publisher_edit_survives_keyring_and_requires_full_drive_on_renewal(self):
        chosen = {**OLD, "browse": True, "edit": True}
        auth.save(KEY, {**chosen, "access_token": "temporary"})
        raw = self.secret.password_store_sync.call_args.args[4]
        self.assertEqual(json.loads(raw), chosen)
        self.secret.password_lookup_sync.return_value = raw
        saved = auth.load(KEY)
        self.assertEqual(saved, chosen)
        self.post.return_value.status_code = 200
        self.post.return_value.json.return_value = {"access_token": "fresh", "scope": DRIVE}
        self.assertEqual(auth.refresh(saved), "fresh")
        self.assertEqual(saved, chosen)
        self.assertEqual(self.post.call_args.kwargs["data"], {**OLD, "grant_type": "refresh_token"})
        for grant in ({}, {"scope": READ}, {"scope": FILE}, {"scope": f"{READ} {FILE}"},
                      {"scope": None}, {"scope": f"{DRIVE} extra"}):
            self.post.return_value.json.return_value = {"access_token": "fresh", **grant}
            with self.subTest(grant=grant), self.assertRaisesRegex(auth.AuthError, "permissions"):
                auth.refresh(saved)
        self.popen.assert_not_called()

    def test_edit_requires_a_browsing_desktop_connection_and_boolean_marker(self):
        for entry in ({**SAVED, "edit": True}, {**SAVED, "browse": True, "edit": True},
                      {**OLD, "edit": True}, {**OLD, "browse": False, "edit": True}):
            with self.subTest(entry=entry), self.assertRaises(auth.AuthError):
                auth.refresh(entry)
        for marker in ("true", 1, 0, None, [], {}):
            self.secret.password_lookup_sync.return_value = json.dumps(
                {**OLD, "browse": True, "edit": marker})
            with self.subTest(marker=marker), self.assertRaises(auth.AuthError):
                auth.load(KEY)
        self.popen.assert_not_called()
        self.post.assert_not_called()

    def test_refresh_rejects_wrong_permissions_and_malformed_marker(self):
        for marker in ("true", 1, 0, None, [], {}):
            self.secret.password_lookup_sync.return_value = json.dumps({**OLD, "browse": marker})
            with self.subTest(marker=marker), self.assertRaises(auth.AuthError):
                auth.load(KEY)
        with self.assertRaises(auth.AuthError):
            auth.refresh({**SAVED, "browse": True})
        self.popen.assert_not_called()
        self.post.assert_not_called()
        self.post.return_value.status_code = 200
        for grant in ({}, {"scope": READ}, {"scope": FILE}, {"scope": None},
                      {"scope": DRIVE}, {"scope": f"{FILE} {READ} {DRIVE}"}):
            self.post.return_value.json.return_value = {"access_token": "fresh", **grant}
            with self.subTest(grant=grant), self.assertRaisesRegex(auth.AuthError, "permissions"):
                auth.refresh({**OLD, "browse": True})
        self.post.return_value.json.return_value = {"access_token": "fresh", "scope": f"{READ} {FILE}"}
        with self.assertRaisesRegex(auth.AuthError, "permissions"):
            auth.refresh(OLD)

    def test_legacy_failures_do_not_echo_server_text(self):
        for status, data in [
            (200, {"access_token": "fake", "scope": "https://www.googleapis.com/auth/drive"}),
            (200, []), (400, {"error": "invalid_grant", "error_description": "sensitive"}),
            (401, {"error": "invalid_client"}), (429, {}), (503, {})]:
            with self.subTest(status=status):
                self.post.return_value.status_code = status
                self.post.return_value.json.return_value = data
                with self.assertRaises(auth.AuthError) as err:
                    auth.refresh(OLD)
                self.assertNotIn("sensitive", str(err.exception))
        self.post.side_effect = auth.requests.Timeout("sensitive")
        with self.assertRaisesRegex(auth.AuthError, "internet") as err:
            auth.refresh(OLD)
        self.assertNotIn("sensitive", str(err.exception))


if __name__ == "__main__":
    unittest.main()
