# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Synthetic Files callbacks, local status changes and icon tests. No real DriveDrop mount."""
import errno
import gc
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
import warnings
from unittest.mock import patch

import gi
from gi.repository import Gio, GLib, GObject

try:
    from nautilus import DriveDrop as ext
except (ImportError, ValueError) as err:
    raise unittest.SkipTest("The Nautilus 4.1 or 4.0 typelib is required") from err


class File(GObject.GObject):
    """A real GObject weak reference with the methods Files exposes to a provider."""
    def __init__(self, provider, path, scheme="file", kind=Gio.FileType.REGULAR):
        super().__init__()
        self.provider, self.path = provider, path
        self.scheme, self.kind = scheme, kind
        self.badges = []
        self.invalidations = 0
        self.thread = threading.get_ident()

    def get_uri_scheme(self):
        return self.scheme

    def get_file_type(self):
        return self.kind

    def get_location(self):
        return Gio.File.new_for_path(str(self.path))

    def add_emblem(self, name):
        assert self.thread == threading.get_ident()
        self.badges.append(name)

    def is_gone(self):
        return False

    def invalidate_extension_info(self):
        assert self.thread == threading.get_ident()
        self.invalidations += 1
        self.badges.clear()
        # Simulate an immediate re-query, including the potential for a refresh loop.
        self.provider.update_file_info(self)


class NautilusTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(warnings.catch_warnings())
        warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"gi\.events")
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.home / "state"
        self.pulse = self.state / "drivedrop/emblems"
        self.pulse.parent.mkdir(parents=True)
        self.pulse.touch()
        self.root = self.home / "DriveDrop"
        self.root.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home),
                                                  "XDG_STATE_HOME": str(self.state),
                                                  "GIO_USE_VFS": "local"}))
        self.provider = ext.DriveDropEmblems()
        self.assertEqual(self.provider._root, self.root)
        self.assertEqual(self.provider._pulse, self.pulse)

    def tearDown(self):
        if self.provider._monitor:
            self.provider._monitor.cancel()
        if self.provider._refresh_id:
            GLib.source_remove(self.provider._refresh_id)

    def until(self, done, limit=3):
        context = GLib.MainContext.default()
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            context.iteration(False)
            if done():
                return
            time.sleep(0.005)
        self.fail("Nautilus refresh did not finish")

    def idle(self):
        self.until(lambda: not self.provider._busy and not self.provider._refresh_id)

    def test_exact_statuses_and_unrecognized_values(self):
        for status, expected in (
            (b"cloud", ["drivedrop-cloud"]),
            (b"downloaded", ["drivedrop-downloaded"]),
            (b"synced", ["drivedrop-synced"]),
            (b"downloaded,synced", ["drivedrop-downloaded", "drivedrop-synced"]),
            (b"cloud,anything", []), (b"", []),
        ):
            with self.subTest(status=status), patch.object(ext.os, "getxattr", return_value=status) as read:
                item = File(self.provider, self.root / "nested" / ("Résumé " + str(status)))
                self.provider.update_file_info(item)
                self.idle()
                self.assertEqual(item.badges, expected)
                self.assertEqual(item.invalidations, int(bool(expected)))
                read.assert_called_once_with(item.path, "user.drivedrop.status", follow_symlinks=False)
        with patch.object(ext.os, "getxattr", side_effect=OSError(errno.ENODATA, "No attribute")):
            item = File(self.provider, self.root / "without-status")
            self.provider.update_file_info(item)
            self.idle()
            self.assertFalse(item.badges)
            self.assertFalse(item.invalidations)

    def test_no_work_for_other_locations_links_and_directories(self):
        for item in (File(self.provider, self.home / "DriveDrop-other/document"),
                     File(self.provider, self.root / "../outside.txt"),
                     File(self.provider, self.root / "remote", scheme="sftp"),
                     File(self.provider, self.root / "dir", kind=Gio.FileType.DIRECTORY),
                     File(self.provider, self.root / "link", kind=Gio.FileType.SYMBOLIC_LINK)):
            self.provider.update_file_info(item)
        self.assertFalse(self.provider._busy)
        self.assertFalse(self.provider._tracked)
        self.assertIsNone(self.provider._monitor)

    def test_real_monitor_and_status_transition_without_a_refresh_loop(self):
        item = File(self.provider, self.root / "picture")
        item.path.write_bytes(b"")
        attribute = "user.drivedrop.status"
        try:
            os.setxattr(item.path, attribute, b"cloud")
        except OSError as exc:
            self.skipTest(f"Temporary filesystem cannot set user xattrs ({exc.errno})")
        self.provider.update_file_info(item)
        self.idle()
        self.assertEqual(item.badges, ["drivedrop-cloud"])
        self.assertIsInstance(self.provider._monitor, Gio.FileMonitor)
        os.setxattr(item.path, attribute, b"downloaded,synced")
        for _ in range(5):
            self.pulse.touch()
        self.until(lambda: item.badges == ["drivedrop-downloaded", "drivedrop-synced"])
        self.idle()
        self.assertEqual(item.invalidations, 2)
        self.provider._changed()
        self.idle()
        self.assertEqual(item.invalidations, 2)
        os.removexattr(item.path, attribute)
        self.pulse.touch()
        self.until(lambda: not item.badges)
        self.idle()
        self.assertEqual(item.invalidations, 3)

    def test_slow_mount_never_blocks_the_ui_and_disposed_files_are_forgotten(self):
        started, release = threading.Event(), threading.Event()
        worker_threads = []
        item = File(self.provider, self.root / "photo")
        reference = item.weak_ref()

        def slow(path):
            worker_threads.append(threading.get_ident())
            started.set()
            release.wait(2)
            return ("drivedrop-cloud",)

        with patch.object(ext, "_badges", side_effect=slow):
            try:
                self.provider.update_file_info(item)
                self.until(started.is_set)
                self.assertNotIn(threading.get_ident(), worker_threads)
                self.assertTrue(self.provider._busy)
                self.assertFalse(item.badges)
                del item
                gc.collect()
                self.assertIsNone(reference())
            finally:
                release.set()
                self.idle()
            self.assertFalse(self.provider._tracked)

    def test_many_files_batch_and_same_file_callbacks_coalesce(self):
        items = [File(self.provider, self.root / str(index)) for index in range(300)]
        with patch.object(ext, "_badges", return_value=("drivedrop-cloud",)) as read:
            for item in items:
                self.provider.update_file_info(item)
                self.provider.update_file_info(item)
            self.idle()
            self.assertEqual(read.call_count, len(items))
            self.assertTrue(all(item.invalidations == 1 for item in items))

    def test_artwork_renders_at_emblem_size(self):
        try:
            import cairo
            gi.require_version("Rsvg", "2.0")
            from gi.repository import Rsvg
        except (ImportError, ValueError):
            self.skipTest("librsvg and Pycairo are needed for the rendering test")
        rect = Rsvg.Rectangle()
        rect.width = rect.height = 16
        for kind in ("cloud", "downloaded", "synced"):
            asset = Path(ext.__file__).with_name(f"emblem-drivedrop-{kind}.svg")
            icon = Rsvg.Handle.new_from_file(str(asset))
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 16, 16)
            self.assertTrue(icon.render_document(cairo.Context(surface), rect))
            self.assertTrue(any(surface.get_data()))
