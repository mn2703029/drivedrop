# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from drivedrop import personal, provision, runtime as rt
from tests.test_publisher import CLIENT, desktop


class ProvisionTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.dest = self.home / "config/drivedrop/google-desktop.json"
        self.enterContext(patch.multiple(rt, PRIVATE_CLIENT=self.dest, FOLDER=self.home / "DriveDrop Demo"))
        self.source = self.home / "sample.json"
        self.source.write_bytes(desktop(auth_uri="https://example.invalid", redirect_uris=["http://localhost"]))
        self.source.chmod(0o600)

    def test_minimal_private_install_and_repeat(self):
        original = self.source.read_bytes()
        self.assertTrue(provision.install(self.source))
        self.assertEqual(json.loads(self.dest.read_bytes()), {"installed": CLIENT})
        self.assertEqual(stat.S_IMODE(self.dest.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.dest.parent.stat().st_mode), 0o700)
        self.assertFalse(provision.install(self.source))
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])
        self.assertEqual(personal._private_client(self.dest)["client_id"], CLIENT["client_id"])

    def test_registration_cannot_replace_another(self):
        provision.install(self.source)
        original = self.dest.read_bytes()
        self.source.write_bytes(desktop(client_secret="other"))
        with self.assertRaisesRegex(provision.SetupError, "Nothing was replaced"):
            provision.install(self.source)
        self.assertEqual(original, self.dest.read_bytes())
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    def test_unsafe_setup_inputs_never_create_a_registration(self):
        for folder in ("DriveDrop", "DriveDrop Demo", "DriveDrop-Portable", "sync"):
            target = self.home / folder / "file.json"
            target.parent.mkdir()
            target.write_bytes(desktop())
            with self.subTest(folder=folder), self.assertRaises(provision.SetupError):
                provision.install(target)
        link = self.home / "link"
        link.symlink_to(self.source)
        with self.assertRaises(provision.SetupError):
            provision.install(link)
        self.source.chmod(0o666)
        with self.assertRaises(provision.SetupError):
            provision.install(self.source)
        self.source.chmod(0o600)
        for raw in (b"bad", b"x"*65537, desktop(project_id="unrelated"), desktop(refresh_token="test")):
            self.source.write_bytes(raw)
            with self.assertRaises(provision.SetupError):
                provision.install(self.source)
        self.assertFalse(self.dest.parent.exists())

    def test_unsafe_destination_never_followed(self):
        self.dest.parent.mkdir(mode=0o700, parents=True)
        self.dest.parent.chmod(0o755)
        with self.assertRaises(provision.SetupError):
            provision.install(self.source)
        self.dest.parent.chmod(0o700)
        self.dest.symlink_to(self.home / "other")
        with self.assertRaises(provision.SetupError):
            provision.install(self.source)
        self.assertFalse((self.home / "other").exists())
        self.assertTrue(self.dest.is_symlink())
        self.dest.unlink()
        self.dest.parent.rmdir()
        self.dest.parent.symlink_to(self.home)
        with self.assertRaises(provision.SetupError):
            provision.install(self.source)

    def test_interrupted_write_has_no_visible_setup_or_debris(self):
        with patch.object(os, "fsync", side_effect=OSError), self.assertRaises(provision.SetupError):
            provision.install(self.source)
        self.assertEqual(list(self.dest.parent.iterdir()), [])


class DemoTests(unittest.TestCase):
    def test_distinct_paths_and_child_profile(self):
        with tempfile.TemporaryDirectory() as home:
            code = """
from drivedrop import profile
profile.rehearsal = True
from drivedrop import runtime as rt, browser, ui
from pathlib import Path
assert rt.FOLDER == Path.home() / 'DriveDrop Demo'
assert rt.STATE == Path.home() / '.local/state/drivedrop-rehearsal'
assert rt.CONFIG.parent == rt.STATUS.parent == rt.WAKE.parent == rt.STATE
assert rt.PRIVATE_CLIENT == Path.home() / '.config/drivedrop-rehearsal/google-desktop.json'
assert rt.UNIT == 'drivedrop-rehearsal.service'
assert ui.APP_ID == 'org.drivedrop.Rehearsal'
assert profile.arguments() == ['--rehearsal']
assert browser.downloads(dict(user_id='a',client_id='b',root_id='c')).parent.name == 'DriveDrop Demo'
"""
            subprocess.run([sys.executable, "-Bs", "-c", code], check=True,
                           env={"HOME": home, "PATH": "/usr/bin:/bin",
                                "PYTHONPATH": os.environ.get("PYTHONPATH", "")})

    def test_dedicated_service_is_transient(self):
        with patch.multiple(rt, REHEARSAL=True, UNIT="drivedrop-rehearsal.service"), \
                patch.object(rt.subprocess, "run", side_effect=[Mock(returncode=c) for c in (3, 0, 0, 5)]) as run:
            self.assertTrue(rt.systemctl("enable", "--now"))
            self.assertTrue(rt.systemctl("restart"))
            self.assertTrue(rt.systemctl("disable", "--now"))
            commands = [call.args[0] for call in run.call_args_list]
            self.assertIn("--collect", commands[1])
            self.assertEqual(commands[1][-2:], ["--rehearsal", "--background"])
            self.assertIn("--unit=drivedrop-rehearsal.service", commands[1])
            self.assertEqual(commands[3][-2:], ["stop", "drivedrop-rehearsal.service"])
            for cmd in commands:
                self.assertNotIn("drivedrop.service", cmd)
