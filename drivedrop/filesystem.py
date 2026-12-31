# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Home/DriveDrop overlay: local uploads and on-demand Drive files."""
from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import errno
import fcntl
import hashlib
import itertools
import os
from pathlib import Path
import re
import shutil
import stat
import threading
import time

from fuse import FUSE, Operations, FuseOSError, fuse_get_context

from . import browser, changes, edits, folders, staging, runtime as rt
from .backing import Backing
from .drive import FOLDER, DriveError
from .sync import Journal, editor_temporary, signature

STATUS = "user.drivedrop.status"
EXTRA = {"Shared with me": "shared", "Shared drives": "drives"}
TTL = 20


def _parts(path):
    if path == "/":
        return ()
    if not path or not path.startswith("/"):
        raise FuseOSError(errno.EINVAL)
    parts = tuple(path[1:].split("/"))
    if any(x in ("", ".", "..") or "\0" in x for x in parts):
        raise FuseOSError(errno.EINVAL)
    return parts


def _editor_save(name, original):
    # A rename over the original gives us context that a create does not.
    # In isolation, report.sqlite and report.bak are ordinary visible drops.
    stem, _, suffix = name.rpartition(".")
    return (editor_temporary(name) or
            (stem == original and (suffix.lower() == "bak" or bool(re.fullmatch(r"[a-zA-Z0-9]{6}", suffix)))))


def _preview():
    # Skip known thumbnailers and desktop indexers. Ordinary programs,
    # including file-copy utilities, must receive real bytes or an error.
    pid = fuse_get_context()[2]
    try:
        name = Path(f"/proc/{pid}/comm").read_text().strip()
        exe = Path(os.readlink(f"/proc/{pid}/exe")).name
    except (OSError, UnicodeError):
        return False
    readers = ("localsearch", "tracker-", "glycin-", "tumblerd", "gnome-thumbnail",
               "gdk-pixbuf-thum", "ffmpegthumbnail", "evince-thumb", "totem-video-thu",
               "gnome-desktop-t", "gnome-epub-thum", "baloo_file")
    return name.startswith(readers) or exe.startswith(readers) or "thumbnailer" in exe


def _name(entry):
    item = entry.item
    kind = item.get("shortcutDetails", {}).get("targetMimeType", item["mimeType"])
    return browser.local_name(dict(item, mimeType=kind))


def _unique(name, item_id, used):
    if name not in used:
        return name
    suffix = Path(name).suffix
    tag = hashlib.sha256(item_id.encode()).hexdigest()[:8]
    for i in itertools.count(1):
        extra = "" if i == 1 else f"-{i}"
        alias = name.removesuffix(suffix) + f" (Drive {tag}{extra})" + suffix
        if alias not in used:
            return alias


def _stamp(item):
    try:
        return int(datetime.fromisoformat(item["modifiedTime"]).timestamp() * 10**9)
    except (KeyError, ValueError, TypeError, OverflowError):
        return 0


def _attrs(info, readonly=False):
    result = {k.removesuffix("_ns"): getattr(info, k) for k in (
        "st_mode", "st_size", "st_nlink", "st_atime_ns", "st_mtime_ns", "st_ctime_ns",
        "st_uid", "st_gid", "st_blocks")}
    if readonly:
        result["st_mode"] = stat.S_IFREG | 0o400
    return result


@dataclass
class Handle:
    parts: tuple
    fd: int | None
    writable: bool = False
    remote: browser.Entry | None = None
    preview: bool = False
    expected: int | None = None


class DriveFiles(Operations):
    use_ns = True

    def __init__(self, cfg, root_fd, client=None, preview=_preview, *, typed_entries=False):
        self.typed_entries = typed_entries
        self.cfg = cfg
        self.local = Backing(root_fd)
        self.root_fd = root_fd
        self.client = client or browser.Browser(cfg, self.local)
        self.preview = preview
        self.dirs = OrderedDict()
        self.places = rt.STATE / "places"
        self.last_change = 0
        self.network = threading.RLock()
        self.handles = {}
        self.scratch = {}
        # Recover editor backups and interrupted saves after a remount.
        if rt.can_edit(cfg):
            with closing(Journal(rt.journal_path(cfg))) as db:
                for path, alias in db.db.execute("SELECT path,alias FROM scratch").fetchall():
                    if staging.ALIAS.fullmatch(alias) and self._local((alias,)):
                        self.scratch[_parts(path)] = (alias,)
                    else:
                        db.db.execute("DELETE FROM scratch WHERE path=?", (path,))
        self.observed = {}
        # A duplicate name can inherit a different Drive ID between a folder
        # listing and Delete. Require a new listing before targeting that ID.
        self.presented = OrderedDict()
        self.serial = itertools.count(1)
        self.pulse = rt.STATE / "emblems"
        self.epoch = time.time_ns()

    def __call__(self, op, *args):
        try:
            return super().__call__(op, *args)
        except (DriveError, rt.SyncError, rt.SetupError, rt.auth.AuthError, rt.helper.HelperError):
            raise FuseOSError(errno.EIO) from None

    def destroy(self, path):
        self.client.close()

    def _forget_scratch(self, parts):
        if parts in self.scratch:
            with closing(Journal(rt.journal_path(self.cfg))) as db:
                db.db.execute("DELETE FROM pending_uploads WHERE alias=?", (self.scratch[parts][0],))
                db.db.execute("DELETE FROM scratch WHERE alias=?", (self.scratch[parts][0],))
            del self.scratch[parts]

    def _real(self, parts):
        alias = self.scratch.get(parts)
        if alias:
            try:
                self.local.stat(alias)
                return alias
            except FileNotFoundError:
                self.scratch.pop(parts, None)
        return parts

    def _local(self, parts):
        try:
            return self.local.stat(self._real(parts))
        except (FileNotFoundError, NotADirectoryError):
            return None

    def _children(self, parts):
        """Only list the directory being opened. No recursive scans or thumbnails."""
        try:
            changed = self.places.stat().st_mtime_ns
        except FileNotFoundError:
            changed = 0
        if changed != self.last_change:
            with self.network:
                self.dirs.clear()
                self.last_change = changed
        stamp = time.monotonic()
        cached = self.dirs.get(parts)
        if cached and stamp - cached[0] < TTL:
            return cached[1]
        with self.network:
            cached = self.dirs.get(parts)
            if cached and stamp - cached[0] < TTL:
                return cached[1]
            overlay = None
            if parts and self._local(parts):
                if not rt.can_edit(self.cfg):
                    return {}
                with closing(Journal(rt.journal_path(self.cfg))) as db:
                    overlay = db.overlay(parts)
                    expected_parent = db.overlay(parts[:-1]) if len(parts) > 1 else self.cfg["root_id"]
                    prefix = "/".join(parts) + "/"
                    subfolders = dict(db.db.execute("""SELECT path,id FROM overlays
                            WHERE substr(path,1,length(?))=?""", (prefix, prefix)))
                if not overlay:
                    return {}
                ident, drive_id = overlay, None
            elif parts:
                parent = self._remote(parts)
                if not parent.folder:
                    raise FuseOSError(errno.ENOTDIR)
                if parent.item["mimeType"] == browser.SHORTCUT:
                    target = parent.item.get("shortcutDetails", {}).get("targetId")
                    if not target:
                        raise FuseOSError(errno.ENOENT)
                    # Resolving a stale shortcut while listing must not open a file.
                    parent = browser.Entry(self.client.session().info(target))
                    if parent.item["mimeType"] != FOLDER:
                        raise FuseOSError(errno.ENOTDIR)
                ident, drive_id = parent.item["id"], parent.item.get("driveId")
            else:
                ident, drive_id = "root", None
            try:
                if overlay:
                    folder = self.client.session().info(overlay)
                    if (folder.get("id") != overlay or folder.get("trashed")
                            or changes.position(folder) != (parts[-1], expected_parent)):
                        return {}
                entries = self.client.listing(ident, drive_id)
                # Offer top-level app folders at the same path on every machine.
                # These are additional views of the same IDs, never copies.
                if not parts and rt.my_drive(self.cfg):
                    prefix = ""
                    with closing(Journal(rt.journal_path(self.cfg))) as db:
                        subfolders = dict(db.db.execute(
                            "SELECT path,id FROM overlays WHERE instr(path,'/')=0"))
                elif (not parts and rt.can_edit(self.cfg) and any(
                        e.item["id"] == self.cfg["root_id"] and
                        e.item.get("appProperties", {}).get("drivedrop") == "root" for e in entries)):
                    with closing(Journal(rt.journal_path(self.cfg))) as db:
                        linked_folders = {r[0] for r in db.db.execute("SELECT id FROM overlays")}
                    try:
                        shared = self.client.listing(self.cfg["root_id"])
                    except DriveError:
                        shared = []
                    entries = entries + [e for e in shared if e.item["mimeType"] == FOLDER and
                          e.item.get("appProperties", {}).get("drivedrop") == "item"
                          and e.item["id"] not in linked_folders]
            except (DriveError, rt.SetupError, rt.auth.AuthError, rt.helper.HelperError):
                self.client.close()
                if cached:
                    return cached[1]
                if not parts or overlay:
                    # Existing local data must remain accessible during an outage.
                    return {}
                raise
            used = set(self.local.names(parts)) if not parts or overlay else set()
            listing = {}
            if not parts:
                for name, target in EXTRA.items():
                    alias = _unique(name, target, used)
                    used.add(alias)
                    listing[alias] = browser.Entry(dict(id=target, name=name, mimeType=FOLDER))
            for entry in entries:
                if entry.item.get("trashed"):
                    continue
                if overlay or (not parts and rt.my_drive(self.cfg)):
                    # Only suppress the exact same Drive ID shown by a local
                    # copy. A same-name sibling or shortcut still needs an alias.
                    if (entry.local and not entry.downloaded and entry.item["mimeType"] != browser.SHORTCUT
                            and entry.local == rt.FOLDER.joinpath(*parts, _name(entry))):
                        continue
                    if (entry.folder and _name(entry) in used and
                            subfolders.get(prefix + _name(entry)) == entry.item["id"]):
                        continue
                name = _unique(_name(entry), entry.item["id"], used)
                used.add(name)
                listing[name] = entry
            self.dirs[parts] = (time.monotonic(), listing)
            self.dirs.move_to_end(parts)
            while len(self.dirs) > 128:
                self.dirs.popitem(last=False)
            return listing

    def _remote(self, parts):
        if not parts:
            raise FuseOSError(errno.EISDIR)
        if parts[-1].startswith("."):
            raise FuseOSError(errno.ENOENT)
        item = self._children(parts[:-1]).get(parts[-1])
        if item is None:
            raise FuseOSError(errno.ENOENT)
        self._remember(parts, item.item["id"])
        return item

    def _remember(self, parts, ident):
        with self.network:
            self.presented.setdefault(parts[:-1], {}).setdefault(parts[-1], ident)
            self.presented.move_to_end(parts[:-1])
            while len(self.presented) > 256:
                self.presented.popitem(last=False)

    def _identity(self, parts, ident):
        known = self.presented.get(parts[:-1], {}).get(parts[-1], ident)
        if known != ident and not (known is None and self._local(parts)):
            raise FuseOSError(errno.ESTALE)

    def _visible_local(self, parts):
        if self._local(parts) is not None:
            return
        self._remote(parts)
        raise FuseOSError(errno.EROFS)

    def _new(self, parts):
        if not parts:
            raise FuseOSError(errno.EEXIST)
        if not self._local(parts[:-1]):
            raise FuseOSError(errno.EROFS)
        if parts[-1].startswith("."):
            return
        if parts[-1] in self._children(parts[:-1]):
            raise FuseOSError(errno.EEXIST)

    def _changed(self, parts, *, edit=False):
        if not edit and not editor_temporary(parts[-1]):
            with self.network:
                self.dirs.pop(parts[:-1], None)
        rt.wake()
        self.pulse.touch(mode=0o600)

    def _status(self, parts):
        # xattrs are requested by Files in bulk. They must never perform network IO.
        if not parts:
            return b""
        local = self._local(parts)
        if local and not stat.S_ISREG(local.st_mode):
            return b""
        with closing(Journal(rt.journal_path(self.cfg))) as db:
            if local:
                checked = db.db.execute(
                    "SELECT 1 FROM copies WHERE path=? AND signature=? AND downloaded=0 LIMIT 1",
                    ("/".join(parts), signature(local))).fetchone()
                return b"synced" if checked else b""
            cached = self.dirs.get(parts[:-1])
            entry = cached[1].get(parts[-1]) if cached else None
            if entry is None or entry.folder:
                return b""
            item = entry.item
            # A successful update can be newer than this directory's cached
            # metadata. Only show a checkmark for the exact verified bytes.
            listed = time.time() - (time.monotonic() - cached[0])
            updated = db.db.execute("""SELECT revision FROM edits JOIN copies USING(id,path,downloaded)
                         WHERE id=? AND verified>?""", (item["id"], listed)).fetchone()
            if updated:
                item = dict(item, md5Checksum=updated[0].removeprefix("md5:"))
            current = browser.entry_for(db, self.cfg, item, self.local)
            if current.downloaded:
                return b"downloaded,synced" if current.synced else b"downloaded"
            return b"synced" if current.synced else b"cloud"

    def getxattr(self, path, name, position=0):
        if name == STATUS:
            return self._status(_parts(path))
        raise FuseOSError(errno.ENODATA)

    def listxattr(self, path):
        return [STATUS]

    def getattr(self, path, fh=None):
        if fh and fh in self.handles:
            h = self.handles[fh]
            if h.fd is not None:
                return _attrs(os.fstat(h.fd), bool(h.remote and not edits.editable(self.cfg, h.remote.item)))
        parts = _parts(path)
        info = self._local(parts)
        if info:
            return _attrs(info)
        entry = self._remote(parts)
        writable = edits.editable(self.cfg, entry.item)
        if entry.local and writable:
            try:
                info = (entry.local.lstat() if entry.downloaded else
                        self.local.stat(entry.local.relative_to(rt.FOLDER).parts))
                if stat.S_ISREG(info.st_mode):
                    return _attrs(info)
            except OSError:
                pass
        size = int(entry.item.get("size") or 0)
        if entry.synced and entry.downloaded:
            try:
                size = entry.local.lstat().st_size
            except OSError:
                pass
        stamp = _stamp(entry.item) or self.epoch
        staging = (rt.can_edit(self.cfg) and (entry.item.get("capabilities", {}).get("canEdit")
                   or entry.item.get("capabilities", {}).get("canAddChildren")
                   or entry.item["id"] in EXTRA.values() or "driveId" in entry.item))
        return dict(st_uid=os.getuid(), st_gid=os.getgid(), st_nlink=2 if entry.folder else 1,
                    st_mode=(stat.S_IFDIR | (0o700 if staging else 0o500)) if entry.folder
                    else (stat.S_IFREG | (0o600 if writable else 0o400)),
                    st_size=size, st_blocks=(size + 511) // 512 if entry.downloaded else 0,
                    st_mtime=stamp, st_ctime=stamp, st_atime=stamp)

    def readdir(self, path, fh):
        parts = _parts(path)
        types = self.local.entry_types(parts) if self._local(parts) else {}
        for alias in list(self.scratch.values()):
            types.pop(alias[0], None)
        for item in list(self.scratch):
            if item[:-1] == parts and (info := self._local(item)):
                types[item[-1]] = stat.S_IFMT(info.st_mode)
        names = set(types)
        remote = self._children(parts)
        with self.network:
            shown = {name: entry.item["id"] for name, entry in remote.items()}
            if names and rt.can_edit(self.cfg):
                with closing(Journal(rt.journal_path(self.cfg))) as db:
                    prefix = "/".join(parts) + ("/" if parts else "")
                    links = dict(db.db.execute("""SELECT path,id FROM edits WHERE downloaded=0
                                 AND substr(path,1,length(?))=?""", (prefix, prefix)))
                    links.update(dict(db.db.execute("""SELECT path,id FROM overlays
                                 WHERE substr(path,1,length(?))=?""", (prefix, prefix))))
                    for name in names:
                        shown[name] = links.get(prefix + name)
            self.presented[parts] = shown
            self.presented.move_to_end(parts)
            while len(self.presented) > 256:
                self.presented.popitem(last=False)
            for path, old in list(self.observed.items()):
                if path[:-1] == parts and shown.get(path[-1]) != old[0]:
                    self.observed.pop(path, None)
        names.update(remote)
        ordered = [".", ".."] + sorted(names)
        if not self.typed_entries:
            return ordered
        # GIO uses dirent types while checking whether a folder can go to
        # Trash. Preserve local overlays and avoid fetching any file bodies.
        for name, entry in remote.items():
            types.setdefault(name, stat.S_IFDIR if entry.folder else stat.S_IFREG)
        types["."] = types[".."] = stat.S_IFDIR
        return [(name, {"st_mode": types[name]}, 0) for name in ordered]

    def _register(self, handle):
        key = next(self.serial)
        self.handles[key] = handle
        return key

    def _local_version(self, parts, fd, writing):
        if not rt.can_edit(self.cfg) or parts in self.scratch or self.preview():
            return
        with closing(Journal(rt.journal_path(self.cfg))) as db:
            version = db.bound("/".join(parts))
            if version:
                if writing and self.observed.get(parts, version) != version:
                    raise FuseOSError(errno.ESTALE)
                info = os.fstat(fd)
                if not os.path.samestat(info, self.local.stat(parts)) or info.st_nlink != 1:
                    raise FuseOSError(errno.ESTALE)
                self.observed[parts] = version

    def open(self, path, flags):
        parts = _parts(path)
        write = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_TRUNC))
        if write:
            # A folder move checks for busy descendants while holding this
            # lock. Register a writer before that check or open the new path.
            with self.network:
                return self._open(parts, flags, write)
        return self._open(parts, flags, write)

    def _open(self, parts, flags, write):
        if self._local(parts):
            fd = self.local.open(self._real(parts), flags & ~os.O_TRUNC)
            try:
                if write:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                self._local_version(parts, fd, write)
                if flags & os.O_TRUNC:
                    os.ftruncate(fd, 0)
                return self._register(Handle(parts, fd, write))
            except BaseException:
                os.close(fd)
                raise
        entry = self._remote(parts)
        if write and not edits.editable(self.cfg, entry.item):
            raise FuseOSError(errno.EROFS)
        if entry.folder:
            raise FuseOSError(errno.EISDIR)
        if entry.item.get("capabilities", {}).get("canDownload") is False:
            raise FuseOSError(errno.EACCES)
        handle = Handle(parts, None, writable=write, remote=entry, preview=self.preview())
        if not write and entry.local and edits.editable(self.cfg, entry.item):
            handle.expected = self.getattr("/" + "/".join(parts))["st_size"]
        if write:
            self._materialize(handle)
            if flags & os.O_TRUNC:
                try:
                    os.ftruncate(handle.fd, 0)
                except BaseException:
                    os.close(handle.fd)
                    raise
        # Google exports have no reliable pre-download length. Opening a native
        # document must obtain the export before the viewer queries its size.
        if not handle.preview and (entry.item["mimeType"] in browser.EXPORTS or
                                   not int(entry.item.get("size") or 0)):
            self._materialize(handle)
        return self._register(handle)

    def _materialize(self, handle):
        with self.network:
            if handle.fd is not None:
                return
            if handle.preview:
                raise FuseOSError(errno.EACCES)
            if not browser.connected(self.cfg):
                raise FuseOSError(errno.ESTALE)
            saved = None
            # A save to an already linked copy need not wait for a round trip.
            # The worker always rechecks permission and revision before sending.
            if handle.writable:
                with closing(Journal(rt.journal_path(self.cfg))) as db:
                    if db.linked(handle.remote.item["id"]):
                        current = browser.entry_for(db, self.cfg, handle.remote.item, self.local)
                        if current.local:
                            saved = current
            try:
                if saved is None:
                    saved = self.client.open(handle.remote, writing=handle.writable)
            except (DriveError, rt.SetupError, rt.auth.AuthError, rt.helper.HelperError):
                self.client.close()
                raise
            if not saved.local:
                raise FuseOSError(errno.EACCES)
            ident = saved.item["id"]
            with closing(Journal(rt.journal_path(self.cfg))) as db:
                row = db.linked(ident)
            if not saved.synced and not row:
                raise FuseOSError(errno.EACCES)
            if handle.writable and (not row or ident != handle.remote.item["id"]):
                raise FuseOSError(errno.EROFS)
            mode = os.O_RDWR if handle.writable else os.O_RDONLY
            parts = saved.local.relative_to(browser.downloads(self.cfg) if saved.downloaded else rt.FOLDER).parts
            with edits.storage(self.cfg, saved.downloaded, self.local) as files:
                fd = files.open(parts, mode)
                try:
                    details = os.fstat(fd)
                    if not stat.S_ISREG(details.st_mode):
                        raise FuseOSError(errno.EIO)
                    if handle.writable:
                        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        with closing(Journal(rt.journal_path(self.cfg))) as db:
                            if db.linked(ident) != row:
                                raise FuseOSError(errno.ESTALE)
                        if (not os.path.samestat(details, files.stat(parts)) or details.st_nlink != 1
                                or self.observed.get(handle.parts, (ident, row[4])) != (ident, row[4])):
                            raise FuseOSError(errno.ESTALE)
                    expected = handle.expected
                    if expected is None:
                        expected = int(handle.remote.item.get("size") or 0) or None
                    if (not handle.writable and expected is not None
                            and handle.remote.item["mimeType"] not in browser.EXPORTS
                            and expected != details.st_size):
                        self.dirs.pop(handle.parts[:-1], None)
                        self.pulse.touch(mode=0o600)
                        raise FuseOSError(errno.ESTALE)
                    if row:
                        self.observed[handle.parts] = (ident, row[4])
                    handle.fd = fd
                    handle.remote = saved
                except BaseException:
                    os.close(fd)
                    raise
            parent = self.dirs.get(handle.parts[:-1])
            if parent and parent[1].get(handle.parts[-1]) and parent[1][handle.parts[-1]].item["id"] == ident:
                parent[1][handle.parts[-1]] = saved
            if saved.downloaded:
                self.pulse.touch(mode=0o600)

    def read(self, path, size, offset, fh):
        handle = self.handles[fh]
        if not size:
            return b""
        if handle.fd is None:
            self._materialize(handle)
        return os.pread(handle.fd, size, offset)

    def create(self, path, mode, fi=None):
        with self.network:
            return self._create(_parts(path), mode)

    def _create(self, parts, mode):
        if rt.can_edit(self.cfg) and len(parts) > 1 and not self._local(parts[:-1]):
            siblings = self._children(parts[:-1])
            if self._local(parts) or parts[-1] in siblings:
                raise FuseOSError(errno.EEXIST)
            fd = staging.begin(self, parts)
        else:
            self._new(parts)
            fd = self.local.create(parts, mode)
        fcntl.flock(fd, fcntl.LOCK_SH)
        return self._register(Handle(parts, fd, True))

    def write(self, path, data, offset, fh):
        h = self.handles[fh]
        if not h.writable:
            raise FuseOSError(errno.EROFS)
        return os.pwrite(h.fd, data, offset)

    def truncate(self, path, length, fh=None):
        if fh is not None:
            h = self.handles[fh]
            if not h.writable:
                raise FuseOSError(errno.EROFS)
            os.ftruncate(h.fd, length)
        else:
            key = self.open(path, os.O_WRONLY)
            try:
                os.ftruncate(self.handles[key].fd, length)
            finally:
                self.release(path, key)
        return 0

    def release(self, path, fh):
        h = self.handles.pop(fh)
        if h.fd is not None:
            os.close(h.fd)
        if h.writable:
            self._changed(h.parts, edit=h.remote is not None)
        return 0

    def fsync(self, path, datasync, fh):
        handle = self.handles[fh]
        if handle.writable:
            os.fsync(handle.fd)
        return 0

    def mkdir(self, path, mode):
        parts = _parts(path)
        if rt.can_edit(self.cfg) and folders._visible(parts):
            return folders.create(self, parts, mode)
        self._new(parts)
        self.local.mkdir(parts, mode)
        self._changed(parts)
        return 0

    def link(self, target, source):
        # DriveDrop publishes its private staging file with link()
        # so a concurrent user file of the same name is never replaced.
        parts, dest = _parts(source), _parts(target)
        if target == source + "~" and rt.can_edit(self.cfg):
            # GIO requests a local safety backup with link() before its rename.
            # A private copy keeps a backup independent of future cloud writes.
            with self.network:
                self._backup(source, target)
            return 0
        if (len(parts) != 1 or len(dest) != 1 or not parts[0].startswith(".drivedrop-")
                or not parts[0].endswith(".part") or not stat.S_ISREG(self.local.stat(parts).st_mode)):
            raise FuseOSError(errno.EPERM)
        self._new(dest)
        os.link(parts[0], dest[0], src_dir_fd=self.root_fd, dst_dir_fd=self.root_fd,
                follow_symlinks=False)
        self._changed(dest)
        return 0

    def _backup(self, source, target):
        parts = _parts(source)
        if self._local(parts):
            src = self.local.open(self._real(parts), os.O_RDONLY)
        else:
            entry = self._remote(parts)
            if not edits.editable(self.cfg, entry.item):
                raise FuseOSError(errno.EROFS)
            handle = Handle(parts, None, True, remote=entry)
            self._materialize(handle)
            src = handle.fd
        with os.fdopen(src, "rb") as original:
            key = self.create(target, 0o600)
            try:
                with os.fdopen(os.dup(self.handles[key].fd), "wb") as backup:
                    shutil.copyfileobj(original, backup, 1024 * 1024)
                    backup.flush()
                    os.fsync(backup.fileno())
            except BaseException:
                self.unlink(target)
                raise
            finally:
                self.release(target, key)

    def _detach(self, parts):
        if rt.can_edit(self.cfg):
            self.observed.pop(parts, None)
            with closing(Journal(rt.journal_path(self.cfg))) as db:
                db.detach("/".join(parts))

    def _organize(self, src, dest=None, *, rmdir=False):
        if not src or dest == ():
            raise FuseOSError(errno.EPERM)
        if src == dest:
            return 0
        with self.network, closing(Journal(rt.journal_path(self.cfg))) as db, db.serialized(interactive=True):
            try:
                if db.db.execute("SELECT 1 FROM folder_moves LIMIT 1").fetchone():
                    raise FuseOSError(errno.EBUSY)
                changed = folders.change(self, db, src, dest, rmdir=rmdir)
                if changed is None:
                    changed = staging.redirect(self, db, src, dest) or changes.change(self, db, src, dest)
            except (DriveError, rt.SyncError, rt.SetupError, rt.auth.AuthError, rt.helper.HelperError):
                self.dirs.clear()
                rt.wake()
                raise FuseOSError(errno.EIO) from None
            if changed:
                self.observed.pop(src, None)
                if dest:
                    self.presented.get(dest[:-1], {}).pop(dest[-1], None)
                if dest:
                    self.observed.pop(dest, None)
                self.dirs.clear()
            else:
                self._visible_local(src)
                if dest:
                    self._new(dest)
                    self.local.rename(self._real(src), dest)
                elif rmdir:
                    self.local.rmdir(src)
                else:
                    self.local.unlink(self._real(src))
                self._forget_scratch(src)
                self._detach(src)
        self._changed(src)
        if dest:
            self._changed(dest)
        return 0

    def unlink(self, path):
        return self._organize(_parts(path))

    def rmdir(self, path):
        return self._organize(_parts(path), rmdir=True)

    def rename(self, old, new):
        src, dest = _parts(old), _parts(new)
        if (src and dest and src != dest and rt.can_edit(self.cfg)
                and src[:-1] == dest[:-1] and _editor_save(src[-1], dest[-1])):
            # Keep the worker out during the destination lookup too. A slow
            # folder refresh can outlast the normal upload settling period.
            with self.network, closing(Journal(rt.journal_path(self.cfg))) as db, db.serialized(interactive=True):
                if self._local(src) and (self._local(dest) or dest[-1] in self._children(dest[:-1])):
                    self._publish(src, dest, db)
                    self._changed(dest, edit=True)
                    return 0
        return self._organize(src, dest)

    def _publish(self, src, dest, db):
        """An editor saved to a sibling and is renaming it over the original."""
        if db.db.execute("SELECT 1 FROM moving UNION ALL SELECT 1 FROM folder_moves LIMIT 1").fetchone():
            raise FuseOSError(errno.EBUSY)
        source = "/".join(self._real(src))
        if db.bound(source):
            raise FuseOSError(errno.EEXIST)
        staging.require_uncommitted(db, source)
        target = self._local(dest)
        if target:
            # GIO reserves an empty .trashinfo file, then atomically publishes
            # its metadata. This is local bookkeeping, never a Drive operation.
            reservation = (changes.trash_info(dest) and src[-1].startswith(dest[-1] + ".")
                           and stat.S_ISREG(target.st_mode) and target.st_nlink == 1
                           and target.st_size == 0)
            if not reservation and not db.bound("/".join(dest)) and dest not in self.scratch:
                raise FuseOSError(errno.EEXIST)
            handle = Handle(dest, self.local.open(self._real(dest), os.O_RDWR), True)
            try:
                fcntl.flock(handle.fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                self._local_version(dest, handle.fd, True)
            except BaseException:
                os.close(handle.fd)
                raise
        else:
            entry = self._remote(dest)
            if not edits.editable(self.cfg, entry.item):
                raise FuseOSError(errno.EROFS)
            handle = Handle(dest, None, True, remote=entry)
            self._materialize(handle)
        try:
            fcntl.flock(handle.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            saved = handle.remote
            downloaded = saved and saved.downloaded
            root = browser.downloads(self.cfg) if downloaded else rt.FOLDER
            path = saved.local.relative_to(root).parts if saved else self._real(dest)
            with edits.storage(self.cfg, downloaded, self.local) as files:
                original = os.fstat(handle.fd)
                sibling = self._real(src)
                info = self.local.stat(sibling)
                if src in self.scratch:
                    staging.pin(db, sibling[0], info)
                if dest in self.scratch:
                    staging.pin(db, path[0], original)
                self.local.chmod(sibling, original.st_mode & 0o700)
                self.local.replace(sibling, files, path, original)
                if dest in self.scratch:
                    staging.pin(db, path[0], info, replaced=True)
                self._forget_scratch(src)
        finally:
            os.close(handle.fd)

    def utimens(self, path, times=None):
        parts = _parts(path)
        # A metadata change between the Drive rename and the local rename
        # would invalidate the pinned file's signature.
        with self.network:
            self._visible_local(parts)
            self.local.utimens(self._real(parts), times)
        return 0

    def chmod(self, path, mode):
        parts = _parts(path)
        with self.network:
            self._visible_local(parts)
            self.local.chmod(self._real(parts), mode)
        return 0

    def statfs(self, path):
        stats = os.fstatvfs(self.root_fd)
        return {name: getattr(stats, name) for name in ("f_bsize", "f_frsize", "f_blocks",
                "f_bfree", "f_bavail", "f_files", "f_ffree", "f_favail", "f_namemax")}


class _Mount(FUSE):
    """Keep mmap available for normal files. Stream exports with unknown lengths."""

    def open(self, path, fip):
        result = super().open(path, fip)
        handle = self.operations.handles[fip.contents.fh]
        entry = handle.remote
        if entry and (entry.item["mimeType"] in browser.EXPORTS or
                      not int(entry.item.get("size") or 0)):
            # Google document metadata can report 0 or a quota size. Linux
            # must use the export's actual byte count, never pad to that size.
            fip.contents.direct_io = 1
        return result


def mount(fd):
    os.umask(0o077)
    cfg = rt.read(rt.CONFIG)
    if (not rt.can_browse(cfg) or cfg.get("paused") or rt.FOLDER.is_mount() or
            rt.FOLDER.is_symlink() or os.fstat(fd).st_uid != os.getuid() or
            not os.path.samestat(os.fstat(fd), rt.FOLDER.stat())):
        return 1
    fs = DriveFiles(cfg, fd, typed_entries=True)
    _Mount(fs, str(rt.FOLDER), foreground=True, fsname="DriveDrop", subtype="drivedrop",
         nonempty=True, auto_unmount=True, default_permissions=True, direct_io=False,
         nodev=True, nosuid=True, noexec=True, attr_timeout=1, entry_timeout=1)
    return 0
