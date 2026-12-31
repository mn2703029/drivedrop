# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""A temporary directory stands in for the local folder. All mounts and children are simulated."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from drivedrop import marker, native


_ROOT = b"61 0 0:1 / / rw,relatime - ext4 /dev/mock rw\n"


def mount_line(folder, *, ident=89, fstype=b"fuse.drivedrop", source=b"DriveDrop",
               root=b"/", user=None):
    point = os.fsencode(folder).replace(b"\\", b"\\134").replace(b" ", b"\\040")
    uid = str(os.getuid()).encode() if user is None else user
    return (str(ident).encode() + b" 61 0:74 " + root + b" " + point +
            b" rw,nosuid,nodev,relatime shared:40 - " + fstype + b" " + source +
            b" rw,user_id=" + uid + b",group_id=1000\n")


class MountTests(unittest.TestCase):
    def setUp(self):
        self.popen = self.enterContext(patch.object(native.subprocess, "Popen"))
        self.run = self.enterContext(patch.object(native.subprocess, "run"))
        self.table = self.enterContext(patch.object(native, "_mountinfo", return_value=_ROOT))
        self.time = self.enterContext(patch.object(native.time, "monotonic", return_value=100.0))
        self.sleep = self.enterContext(patch.object(native.time, "sleep", side_effect=self.startup))
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = base / "Drive Drop\\test"
        self.folder.mkdir()
        self.cfg = {"key": "private", "browse": True}
        self.mount = native.Mount(self.cfg, self.folder)
        self.child = self.popen.return_value
        self.child.poll.return_value = None

    def mounted(self, **fields):
        self.table.return_value = _ROOT + mount_line(self.folder, **fields)

    def startup(self, delay):
        self.time.return_value += delay
        self.mounted()

    def unmounted(self, *args, **options):
        self.table.return_value = _ROOT
        return 0

    def test_launch_hands_only_original_fd_to_child(self):
        self.assertTrue(marker.ensure(self.folder))
        local = self.folder / "original"
        local.write_bytes(b"local")
        self.child.wait.side_effect = self.unmounted
        with self.mount as mount:
            self.popen.assert_not_called()
            fd = mount.fd
            self.assertTrue(os.path.samestat(os.fstat(fd), self.folder.stat()))
            self.assertFalse(os.get_inheritable(fd))
            self.assertEqual(os.listdir(fd), ["original"])
            self.assertIsNone(mount.check())
            cmd = self.popen.call_args.args[0]
            self.assertEqual(cmd, [sys.executable, "-Es", str(Path(native.__file__).resolve().parent.parent),
                                   "--native-mount", str(fd)])
            options = self.popen.call_args.kwargs
            self.assertEqual(options["pass_fds"], (fd,))
            self.assertFalse(options.get("shell"))
            self.assertEqual(options["stderr"], subprocess.DEVNULL)
            self.assertEqual(mount.mount_id, 89)
            self.time.return_value += 30
            self.assertIsNone(mount.check())
            self.sleep.assert_called_once()
            self.popen.assert_called_once()
        self.child.terminate.assert_called_once()
        self.run.assert_not_called()
        with self.assertRaises(OSError):
            os.fstat(fd)
        self.assertEqual(local.read_bytes(), b"local")

    def test_ordinary_file_with_old_shortcut_name_survives(self):
        local = self.folder / marker.NAME
        local.write_text("user document")
        with self.mount:
            self.assertEqual(local.read_text(), "user document")
        self.popen.assert_not_called()
        self.run.assert_not_called()

    def test_never_follows_links_or_creates_missing_directory(self):
        link = self.folder.parent / "shortcut"
        link.symlink_to(self.folder)
        missing = self.folder.parent / "missing"
        self.assertTrue(marker.ensure(self.folder))
        for path in (link, missing, self.folder / marker.NAME):
            with self.subTest(path=path), self.assertRaises(native.MountError):
                with native.Mount(self.cfg, path):
                    self.fail("Entered an unsafe folder")
        self.assertFalse(missing.exists())
        self.assertTrue(marker.is_marker(self.folder))
        self.popen.assert_not_called()
        self.run.assert_not_called()

    def test_foreign_or_unverified_mount_is_never_detached(self):
        self.assertTrue(marker.ensure(self.folder))
        for lines in (
            b"", b"malformed", _ROOT + mount_line(self.folder, user=b"999999"),
            _ROOT + mount_line(self.folder, user=b""),
            _ROOT + mount_line(self.folder, fstype=b"fuse.other"),
            _ROOT + mount_line(self.folder, source=b"foreign"),
            _ROOT + mount_line(self.folder, root=b"/bind"),
            _ROOT + mount_line(self.folder) + mount_line(self.folder, ident=91),
            _ROOT + mount_line(self.folder / "nested"),
        ):
            self.table.return_value = lines
            with self.subTest(lines=lines), self.assertRaises(native.MountError):
                with self.mount:
                    self.fail("Entered an unsafe folder")
        self.assertTrue(marker.is_marker(self.folder))
        self.run.assert_not_called()
        self.popen.assert_not_called()

    def test_stale_owned_mount_released_before_preopen(self):
        self.mounted()
        self.run.side_effect = self.unmounted
        with self.mount as mount:
            self.assertTrue(os.path.samestat(self.folder.stat(), os.fstat(mount.fd)))
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args[0],
                         ["/usr/bin/fusermount", "-u", "-z", str(self.folder)])

    def test_stale_mount_must_disappear_before_preopen(self):
        self.mounted()
        with self.assertRaises(native.MountError):
            with self.mount:
                self.fail("Opened a stale mount")
        self.assertIsNone(self.mount.fd)
        self.run.assert_called_once()
        self.popen.assert_not_called()

    def test_mount_id_rechecked_just_before_detach(self):
        self.table.side_effect = [_ROOT + mount_line(self.folder), _ROOT + mount_line(self.folder, ident=90)]
        with self.assertRaises(native.MountError):
            with self.mount:
                self.fail("Opened a replacement mount")
        self.run.assert_not_called()

    def test_replaced_folder_is_not_used_after_preopen(self):
        with self.mount as mount:
            self.folder.rename(self.folder.with_name("original"))
            self.folder.mkdir()
            (self.folder / "do-not-upload").write_bytes(b"private")
            self.assertIsInstance(mount.check(), str)
            self.assertEqual(os.listdir(mount.fd), [])
        self.popen.assert_not_called()
        self.run.assert_not_called()

    def test_spawn_failure_has_cooldown_and_keeps_fd_open(self):
        self.popen.side_effect = [OSError("sensitive"), self.child]
        self.child.wait.side_effect = self.unmounted
        with self.mount as mount:
            error = mount.check()
            self.assertIsInstance(error, str)
            self.assertNotIn("sensitive", error)
            self.assertTrue(os.path.samestat(os.fstat(mount.fd), self.folder.stat()))
            self.assertEqual(mount.check(), error)
            self.popen.assert_called_once()
            self.time.return_value += native._COOLDOWN
            self.assertIsNone(mount.check())
            self.assertEqual(mount.mount_id, 89)
            self.assertIsNone(mount.error)
            self.assertEqual(self.popen.call_count, 2)

    def test_startup_waits_for_mount_table_confirmation(self):
        def delayed(delay):
            self.time.return_value += delay
            if self.sleep.call_count == 3:
                self.mounted(ident=123)

        self.sleep.side_effect = delayed
        self.child.wait.side_effect = self.unmounted
        with self.mount as mount:
            self.assertIsNone(mount.check())
            self.assertEqual(mount.mount_id, 123)
            self.assertEqual(self.sleep.call_count, 3)
            self.popen.assert_called_once()

    def test_exit_during_startup_returns_error_then_recovers_on_same_fd(self):
        self.child.poll.return_value = 1
        self.child.wait.side_effect = self.unmounted
        with self.mount as mount:
            fd = mount.fd
            self.assertEqual(mount.check(), native._FAILED)
            self.assertIsNone(mount.mount_id)
            self.assertIsNone(mount.child)
            self.sleep.assert_not_called()
            self.child.terminate.assert_not_called()
            self.assertEqual(mount.check(), native._FAILED)
            self.popen.assert_called_once()
            self.time.return_value += native._COOLDOWN
            self.child.poll.return_value = None
            self.assertIsNone(mount.check())
            self.assertEqual(mount.mount_id, 89)
            self.assertEqual(mount.fd, fd)
            self.assertEqual(self.popen.call_count, 2)
            self.assertEqual(self.popen.call_args.kwargs["pass_fds"], (fd,))

    def test_foreign_mount_appearing_during_startup_is_not_accepted_or_detached(self):
        self.sleep.side_effect = lambda delay: self.mounted(source=b"foreign")
        with self.mount as mount:
            self.assertEqual(mount.check(), native._UNSAFE)
            self.assertIsNone(mount.mount_id)
            self.unmounted()
        self.run.assert_not_called()

    def test_child_exit_unmounts_before_restart(self):
        self.run.side_effect = self.unmounted
        with self.mount as mount:
            self.assertIsNone(mount.check())
            self.child.poll.return_value = 1
            self.assertIsInstance(mount.check(), str)
            self.run.assert_called_once()
            self.child.terminate.assert_not_called()
            self.time.return_value += native._COOLDOWN
            self.child.poll.return_value = None
            self.assertIsNone(mount.check())
            self.assertEqual(self.popen.call_count, 2)

    def test_never_mounted_child_times_out(self):
        def advance(delay):
            self.time.return_value += delay

        self.sleep.side_effect = advance
        with patch.object(native, "_STARTUP", 0.25), self.mount as mount:
            self.assertEqual(mount.check(), native._FAILED)
            self.assertAlmostEqual(self.time.return_value, 100.25)
            self.assertIsNone(mount.mount_id)
            self.assertIsNone(mount.child)
            self.assertTrue(os.path.samestat(os.fstat(mount.fd), self.folder.stat()))
        self.child.terminate.assert_called_once()
        self.run.assert_not_called()

    def test_disappearing_confirmed_mount_fails_without_another_startup_wait(self):
        with self.mount as mount:
            self.assertIsNone(mount.check())
            self.unmounted()
            self.sleep.reset_mock()
            self.assertEqual(mount.check(), native._FAILED)
            self.sleep.assert_not_called()
            self.assertIsNone(mount.mount_id)
        self.child.terminate.assert_called_once()
        self.run.assert_not_called()

    def test_unresponsive_mount_gets_killed_and_owned_mount_removed(self):
        self.child.wait.side_effect = [subprocess.TimeoutExpired("fake", 3), -9]
        self.run.side_effect = self.unmounted
        with self.mount as mount:
            self.assertIsNone(mount.check())
        self.child.terminate.assert_called_once()
        self.child.kill.assert_called_once()
        self.run.assert_called_once()

    def test_stuck_child_cannot_prevent_verified_detach(self):
        self.child.wait.side_effect = subprocess.TimeoutExpired("fake", 2)
        self.run.side_effect = self.unmounted
        with self.assertRaises(SystemExit):
            with self.mount as mount:
                self.assertIsNone(mount.check())
                raise SystemExit()
        self.child.kill.assert_called_once()
        self.run.assert_called_once()
        self.assertIsNone(self.mount.fd)

    def test_worker_exit_preserves_original_exception_and_replacement(self):
        with self.assertRaises(SystemExit):
            with self.mount as mount:
                self.assertIsNone(mount.check())
                self.mounted(ident=100)
                self.assertIsInstance(mount.check(), str)
                raise SystemExit()
        self.child.terminate.assert_called_once()
        self.run.assert_not_called()
        self.assertIsNone(self.mount.fd)


if __name__ == "__main__":
    unittest.main()
