# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""No real profile, Google account, network, browser, or keyring."""
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch, Mock

from drivedrop import auth, cloud, helper, runtime


class CloudLoginTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.home),
            "GOOGLE_APPLICATION_CREDENTIALS": "other-account", "CLOUDSDK_CONFIG": "outside",
            "CLOUDSDK_AUTH_ACCESS_TOKEN": "not-this-app", "CLOUDSDK_CORE_ACCOUNT": "outside"}))
        self.enterContext(patch.object(runtime, "STATE", self.home))
        # This fixture exercises the generic build's original CLI / personal login.
        self.enterContext(patch.multiple(runtime, REQUIRE_PUBLISHER=self.home/"REQUIRE_PUBLISHER",
                                         BUNDLED_CLIENT=self.home / "desktop-client",
                                         PRIVATE_CLIENT=self.home/"private.json",
                                         PUBLISHER_CLIENT=self.home/"publisher.json"))
        self.enterContext(patch.object(runtime, "CONFIG", self.home/"app.json"))
        self.enterContext(patch.object(runtime, "FOLDER", self.home/"DriveDrop"))
        self.get = self.enterContext(patch.object(helper, "executable", return_value=Path("/test/gcloud")))
        self.commands = []
        self.cancel = threading.Event()
        self.login = self.enterContext(patch.object(cloud.subprocess, "Popen", side_effect=self.run_fake))
        self.secret = self.enterContext(patch.object(auth, "Secret"))
        self.drive = self.enterContext(patch.object(runtime, "Drive"))
        self.drive.return_value.account.return_value = ("id1", "test@example.com")

    def run_fake(self, args, cwd, env, **kwargs):
        self.commands.append(args)
        self.assertEqual(cwd.parent, self.home)
        self.assertEqual(env["CLOUDSDK_CONFIG"], str(cwd))
        self.assertEqual(cwd.stat().st_mode & 0o777, 0o700)
        self.assertNotIn("GOOGLE_APPLICATION_CREDENTIALS", env)
        self.assertNotIn("CLOUDSDK_CORE_ACCOUNT", env)
        self.assertNotIn("CLOUDSDK_AUTH_ACCESS_TOKEN", env)
        self.assertEqual(env["CLOUDSDK_CORE_DISABLE_FILE_LOGGING"], "true")
        self.assertEqual(env["CLOUDSDK_CORE_DISABLE_USAGE_REPORTING"], "true")
        self.assertEqual(kwargs["stderr"], cloud.subprocess.DEVNULL)
        proc = Mock(returncode=0)
        proc.poll.return_value = 0
        if args[2] == "login":
            self.assertIn("--enable-gdrive-access", args)
            self.assertIn("--launch-browser", args)
            self.assertNotIn("--update-adc", args)
            (cwd/"credentials.db").write_bytes(b"temporary test data")
            (cwd/"access_tokens.db").write_bytes(b"cached-token")
            (cwd/"configurations").mkdir()
            (cwd/"configurations/config_default").write_text("fake-user")
            (cwd/"active_config").write_text("default")
            proc.communicate.return_value = (None,None)
        else:
            self.assertEqual(args[2], "print-access-token")
            self.assertEqual((cwd/"credentials.db").read_bytes(), b"temporary test data")
            self.assertEqual((cwd/"configurations/config_default").read_text(), "fake-user")
            proc.communicate.return_value = (b"temporary-access-token\n", None)
        return proc

    def test_isolated_sign_in_and_keyring_roundtrip(self):
        credentials, uid, email = runtime.sign_in(self.cancel, "cloud")
        self.assertEqual((uid,email), ("id1", "test@example.com"))
        self.assertTrue(self.get.call_args.kwargs["install"])
        self.assertEqual(credentials["access_token"], "temporary-access-token")
        self.assertFalse(list(self.home.iterdir()))
        self.secret.password_store_sync.assert_not_called()
        auth.save("id",credentials)
        data=self.secret.password_store_sync.call_args.args[4]
        self.assertNotIn("access_token",data)
        self.assertEqual(set(json.loads(data)["profile"]), {"credentials.db", "active_config", "configurations/config_default"})
        self.secret.password_lookup_sync.return_value = data
        self.assertEqual(auth.refresh(auth.load("id")), "temporary-access-token")
        self.assertFalse(self.get.call_args.kwargs.get("install",False))
        self.assertEqual([line[2] for line in self.commands],["login","print-access-token","print-access-token"])
        self.assertFalse(list(self.home.iterdir()))

    def test_cancellation_and_failure_leave_no_credentials(self):
        self.cancel.set()
        with self.assertRaises(auth.AuthError):
            runtime.sign_in(self.cancel, "cloud")
        self.login.assert_not_called()
        self.cancel.clear()
        proc=Mock(returncode=1)
        proc.communicate.return_value = (b"should-not-log-this",None)
        self.login.side_effect = lambda *a,**kw:proc
        with self.assertRaises(auth.AuthError) as error:
            runtime.sign_in(self.cancel, "cloud")
        self.assertNotIn("should-not-log",str(error.exception))
        self.assertFalse(list(self.home.iterdir()))

    def test_cannot_restore_unexpected_paths(self):
        profile={"credentials.db":"AA==","configurations/config_default":"AA==","../outside":"AA=="}
        with self.assertRaises(auth.AuthError):
            cloud.refresh({"profile":profile})
        self.assertFalse(list(self.home.iterdir()))
        self.login.assert_not_called()

    def test_method_never_changes_implicitly(self):
        runtime.write(runtime.CONFIG, {"client_id":auth.CLIENT_ID,"user_id":"id1"})
        with self.assertRaisesRegex(runtime.SetupError, "original sign-in"):
            runtime.sign_in(self.cancel,"cloud")
        self.drive.assert_not_called()

    def test_desktop_client_stays_outside_drop_folder(self):
        with self.assertRaises(runtime.SetupError):
            runtime.sign_in(self.cancel,"desktop",runtime.FOLDER/"secret.json")
        self.login.assert_not_called()
        with patch.object(runtime.personal,"authorize",return_value={
            "client_id":"test.apps.googleusercontent.com","access_token":"test"}) as authorize:
            data=runtime.sign_in(self.cancel,"desktop",runtime.PUBLISHER_CLIENT)
        self.assertEqual(data[1],"id1")
        authorize.assert_called_once_with(runtime.PUBLISHER_CLIENT,self.cancel)
        self.get.assert_not_called()
