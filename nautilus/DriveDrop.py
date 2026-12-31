# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""DriveDrop emblems for GNOME Files. No network, account or document access."""
from collections import OrderedDict
import os
from pathlib import Path
import threading
import time

import gi

try:
    gi.require_version("Nautilus", "4.1")
except ValueError:
    gi.require_version("Nautilus", "4.0")
from gi.repository import Gio, GLib, GObject, Nautilus

_BADGES = {
    b"cloud": ("drivedrop-cloud",),
    b"downloaded": ("drivedrop-downloaded",),
    b"downloaded,synced": ("drivedrop-downloaded", "drivedrop-synced"),
    b"synced": ("drivedrop-synced",),
}
_BATCH = 128
_MAX_TRACKED = 16384


def _badges(path):
    try:
        value = os.getxattr(path, "user.drivedrop.status", follow_symlinks=False)
    except OSError:
        return ()
    return _BADGES.get(value, ())


class DriveDropEmblems(GObject.GObject, Nautilus.InfoProvider):
    def __init__(self):
        super().__init__()
        self._root = Path.home() / "DriveDrop"
        state = Path(os.environ.get("XDG_STATE_HOME", ""))
        if not state.is_absolute():
            state = Path.home() / ".local" / "state"
        self._pulse = state / "drivedrop" / "emblems"
        self._monitor = None
        self._refresh_id = 0
        self._tracked = OrderedDict()
        self._pending = OrderedDict()
        self._busy = False

    def update_file_info(self, file):
        # Nautilus calls this on its UI thread for every file on the desktop.
        # Inspect cached GIO data only. Never stat, resolve or open the file here.
        if file.get_uri_scheme() != "file" or file.get_file_type() != Gio.FileType.REGULAR:
            return
        raw = file.get_location().get_path()
        if not raw:
            return
        path = Path(os.path.normpath(raw))
        if path == self._root or not path.is_relative_to(self._root):
            return
        if self._monitor is None:
            try:
                self._monitor = Gio.File.new_for_path(str(self._pulse)).monitor_file(
                    Gio.FileMonitorFlags.NONE, None)
                self._monitor.connect("changed", self._changed)
            except GLib.Error:
                # Updates triggered by Files still work if local monitoring is unavailable.
                self._monitor = False

        entry = self._tracked.get(path)
        if entry is None:
            # A GObject weak reference survives individual Python wrappers and
            # never keeps a closed directory or its files alive.
            self._tracked[path] = (file.weak_ref(), (), 0)
            if len(self._tracked) > _MAX_TRACKED:
                old, _ = self._tracked.popitem(last=False)
                self._pending.pop(old, None)
        else:
            ref, icons, checked = entry
            self._tracked.move_to_end(path)
            if ref() == file:
                for name in icons:
                    file.add_emblem(name)
                if time.monotonic() - checked < 2:
                    return
            else:
                self._tracked[path] = (file.weak_ref(), (), 0)
        self._pending[path] = None
        self._schedule()

    def _changed(self, *_):
        # One change can result in several GFileMonitor events.
        if not self._refresh_id:
            self._refresh_id = GLib.timeout_add(200, self._refresh)

    def _refresh(self):
        self._refresh_id = 0
        self._pending.update(dict.fromkeys(self._tracked))
        self._schedule()
        return GLib.SOURCE_REMOVE

    def _schedule(self):
        if self._pending and not self._busy:
            self._busy = True
            GLib.timeout_add(20, self._start_batch)

    def _start_batch(self):
        paths = []
        for _ in range(min(len(self._pending), _BATCH)):
            path, _ = self._pending.popitem(last=False)
            if self._tracked[path][0]() is not None:
                paths.append(path)
            else:
                del self._tracked[path]
        if not paths:
            self._busy = False
            self._schedule()
            return GLib.SOURCE_REMOVE

        def read():
            # A stalled FUSE mount can block at most one background thread.
            results = [(path, _badges(path)) for path in paths]
            GLib.idle_add(self._apply, results)

        threading.Thread(target=read, name="DriveDrop badges", daemon=True).start()
        return GLib.SOURCE_REMOVE

    def _publish(self, ref):
        # Notify Files once its info-provider pass has finished.
        file = ref()
        if file and not file.is_gone() and GObject.signal_lookup("changed", file.__gtype__):
            file.emit("changed")
        return GLib.SOURCE_REMOVE

    def _apply(self, results):
        try:
            for path, icons in results:
                entry = self._tracked.get(path)
                if entry is None:
                    continue
                ref, old, _ = entry
                file = ref()
                if file is None or file.is_gone() or file.get_location().get_path() != str(path):
                    del self._tracked[path]
                    self._pending.pop(path, None)
                    continue
                self._tracked[path] = (ref, icons, time.monotonic())
                # Publish the new cache before the callback, and only when different.
                if old != icons:
                    file.invalidate_extension_info()
                    GLib.timeout_add(100, self._publish, ref)
        finally:
            self._busy = False
            self._schedule()
        return GLib.SOURCE_REMOVE
