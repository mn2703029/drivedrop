# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline OAuth tests. Exercise the real loopback listener with a fake browser."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import hashlib
import http.client
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from drivedrop import auth, personal


CLIENT = {"client_id": "test.apps.googleusercontent.com", "client_secret": "fake-client-secret"}
SAVED = {**CLIENT, "refresh_token": "fake-refresh"}
CREDS = {**SAVED, "access_token": "fake-access"}
SCOPE = "https://www.googleapis.com/auth/drive.file"
READ = "https://www.googleapis.com/auth/drive.readonly"
DRIVE = "https://www.googleapis.com/auth/drive"


class PersonalTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "client.json"
        self.path.write_text(json.dumps({"installed": {
            **CLIENT, "token_uri": "https://invalid.invalid", "auth_uri": "https://invalid.invalid",
        }}))
        self.cancel = threading.Event()
        self.secret = self.enterContext(patch.object(auth, "Secret"))
        self.browser = self.enterContext(patch.object(personal, "Gio")).AppInfo.launch_default_for_uri
        self.post = self.enterContext(patch.object(personal.requests, "post"))
        self.enterContext(patch.object(personal, "_WAIT", 5))
        self.response = self.post.return_value
        self.response.status_code = 200
        self.response.json.return_value = {
            "access_token": "fake-access", "refresh_token": "fake-refresh", "scope": SCOPE,
        }

    def simulate_browser(self, *callbacks):
        pool = self.enterContext(ThreadPoolExecutor(max_workers=1))

        def visit(redirect, state):
            for params, expected in callbacks:
                conn = http.client.HTTPConnection("127.0.0.1", redirect.port, timeout=3)
                try:
                    query = urlencode({"state": state, **params})
                    conn.request("GET", redirect.path + "?" + query)
                    reply = conn.getresponse()
                    self.assertEqual(reply.status, expected)
                    body = reply.read()
                    self.assertNotIn(b"fake-code", body)
                    if expected == 200:
                        self.assertEqual(reply.getheader("Cache-Control"), "no-store")
                        self.assertIn(b"DriveDrop", body)
                finally:
                    conn.close()

        def launch(url, context):
            self.assertEqual(url.split("?")[0], "https://accounts.google.com/o/oauth2/v2/auth")
            self.params = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
            redirect = urlsplit(self.params["redirect_uri"])
            self.assertEqual((redirect.scheme, redirect.hostname), ("http", "127.0.0.1"))
            self.assertTrue(redirect.port)
            self.future = pool.submit(visit, redirect, self.params["state"])
            return True

        self.browser.side_effect = launch

    def test_browser_pkce_ignores_wrong_state_and_uses_fixed_endpoints(self):
        self.simulate_browser(({"state": "wrong", "code": "mismatch"}, 400),
                              ({"code": "fake-code"}, 200))
        with redirect_stderr(io.StringIO()) as log:
            self.assertEqual(personal.authorize(self.path, self.cancel), CREDS)
            self.future.result()
        self.assertNotIn("fake-code", log.getvalue())
        self.secret.password_store_sync.assert_not_called()
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.args, ("https://oauth2.googleapis.com/token",))
        self.assertFalse(self.post.call_args.kwargs["allow_redirects"])
        self.assertIs(self.post.call_args.kwargs["auth"], personal.oauth_request)
        data = self.post.call_args.kwargs["data"].copy()
        verifier = data.pop("code_verifier")
        self.assertTrue(43 <= len(verifier) <= 128)
        digest = hashlib.sha256(verifier.encode()).digest()
        self.assertEqual(data, {**CLIENT, "code": "fake-code", "grant_type": "authorization_code",
                                "redirect_uri": self.params["redirect_uri"]})
        self.assertEqual(self.params["code_challenge"], base64.urlsafe_b64encode(digest).decode().rstrip("="))
        self.assertEqual(self.params["code_challenge_method"], "S256")
        self.assertEqual(self.params["scope"], SCOPE)
        self.assertEqual(self.params["access_type"], "offline")
        self.assertEqual(self.params["prompt"], "consent select_account")
        self.assertNotIn("client_secret", self.params)
        self.assertNotIn("code_verifier", self.params)

    def test_publisher_requests_full_drive_and_records_edit_permission(self):
        self.simulate_browser(({"code": "fake-code"}, 200))
        self.response.json.return_value["scope"] = DRIVE
        self.assertEqual(personal.authorize(self.path, self.cancel, browse=True),
                         {**CREDS, "browse": True, "edit": True})
        self.future.result()
        self.assertEqual(self.params["scope"], DRIVE)
        self.assertEqual(self.params["prompt"], "consent select_account")
        self.assertNotIn("browse", self.post.call_args.kwargs["data"])
        self.assertNotIn("edit", self.post.call_args.kwargs["data"])

    def test_publisher_requires_explicit_boolean_and_exact_full_grant(self):
        with self.assertRaises(auth.AuthError):
            personal.authorize(self.path, self.cancel, browse="false")
        self.browser.assert_not_called()
        with patch.object(personal, "_browser_code", return_value=("code", "http://127.0.0.1:34567/")):
            for scope in (SCOPE, READ, None, [DRIVE], f"{SCOPE} {READ}", f"{DRIVE} other"):
                self.response.json.return_value["scope"] = scope
                with self.subTest(scope=scope), self.assertRaisesRegex(auth.AuthError, "permissions"):
                    personal.authorize(self.path, self.cancel, browse=True)
            del self.response.json.return_value["scope"]
            with self.assertRaisesRegex(auth.AuthError, "permissions"):
                personal.authorize(self.path, self.cancel, browse=True)

    def test_user_denied_access(self):
        self.simulate_browser(({"error": "access_denied"}, 200))
        with self.assertRaisesRegex(auth.AuthError, "declined"):
            personal.authorize(self.path, self.cancel)
        self.future.result()
        self.post.assert_not_called()

    def test_bad_json_and_wrong_app_type(self):
        for data in ("{", "null", '{"installed":[]}', json.dumps({"web": CLIENT}),
                     json.dumps({"installed": {"client_id": "wrong"}})):
            with self.subTest(data=data):
                self.path.write_text(data)
                with self.assertRaisesRegex(auth.AuthError, "Desktop app"):
                    personal.authorize(self.path, self.cancel)
        self.browser.assert_not_called()

    def test_cancellation_before_and_after_opening_browser(self):
        self.cancel.set()
        with self.assertRaisesRegex(auth.AuthError, "canceled"):
            personal.authorize(self.path, self.cancel)
        self.browser.assert_not_called()
        self.cancel.clear()
        self.browser.side_effect = lambda *_: self.cancel.set() or True
        with self.assertRaisesRegex(auth.AuthError, "canceled"):
            personal.authorize(self.path, self.cancel)
        self.post.assert_not_called()

    def test_no_browser_and_timeout(self):
        self.browser.return_value = False
        with self.assertRaisesRegex(auth.AuthError, "browser"):
            personal.authorize(self.path, self.cancel)
        self.browser.return_value = True
        with patch.object(personal, "_WAIT", 0), self.assertRaisesRegex(auth.AuthError, "timed out"):
            personal.authorize(self.path, self.cancel)
        self.post.assert_not_called()

    def test_sign_in_requires_offline_access(self):
        self.simulate_browser(({"code": "fake-code"}, 200))
        self.response.json.return_value = {"access_token": "fake-access", "scope": SCOPE}
        with self.assertRaisesRegex(auth.AuthError, "background"):
            personal.authorize(self.path, self.cancel)
        self.future.result()

    def test_refresh(self):
        self.response.json.return_value = {"access_token": "new"}
        self.assertEqual(auth.refresh(CREDS), "new")
        self.assertEqual(self.post.call_args.kwargs["data"], {**SAVED, "grant_type": "refresh_token"})
        self.browser.assert_not_called()

    def test_rejects_broader_permissions(self):
        self.simulate_browser(({"code": "fake-code"}, 200))
        self.response.json.return_value["scope"] = DRIVE
        with self.assertRaisesRegex(auth.AuthError, "permissions"):
            personal.authorize(self.path, self.cancel)
        self.future.result()

    def test_errors_do_not_display_server_text(self):
        with patch.object(personal, "_browser_code", return_value=("code", "http://127.0.0.1:34567/")):
            for status, result in [
                (200, []), (400, {"error": "invalid_client", "description": "sensitive"}),
                (403, {"error": "access_denied", "description": "sensitive"}), (429, {}), (500, {}),
            ]:
                with self.subTest(status=status):
                    self.response.status_code = status
                    self.response.json.return_value = result
                    with self.assertRaises(auth.AuthError) as err:
                        personal.authorize(self.path, self.cancel)
                    self.assertNotIn("sensitive", str(err.exception))
            self.post.side_effect = personal.requests.Timeout("sensitive")
            with self.assertRaisesRegex(auth.AuthError, "internet") as err:
                personal.authorize(self.path, self.cancel)
            self.assertNotIn("sensitive", str(err.exception))

    def test_public_id_only_publisher_authorizes_and_refreshes(self):
        self.path.write_text(json.dumps({"installed": {"client_id": CLIENT["client_id"]}}))
        self.response.json.return_value["scope"] = DRIVE
        self.simulate_browser(({"code": "fake-code"}, 200))
        saved = personal.authorize(self.path, self.cancel, browse=True)
        self.future.result()
        self.assertNotIn("client_secret", saved)
        self.assertNotIn("client_secret", self.post.call_args.kwargs["data"])
        self.assertEqual(self.params["scope"], DRIVE)
        self.assertEqual(auth.refresh(saved), "fake-access")
        self.assertNotIn("client_secret", self.post.call_args.kwargs["data"])
        self.assertEqual(self.post.call_args.kwargs["data"]["grant_type"], "refresh_token")


if __name__ == "__main__":
    unittest.main()
