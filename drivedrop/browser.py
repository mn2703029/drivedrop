# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""On-demand Drive access. Listing a directory never fetches file contents."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import unicodedata

from . import runtime as rt
from .drive import FOLDER, ItemError
from .sync import Journal, signature, checksum, DIR_FLAGS, alternate

GOOGLE = "application/vnd.google-apps."
SHORTCUT = GOOGLE + "shortcut"
OFFICE = "application/vnd.openxmlformats-officedocument."
EXPORTS = {
    GOOGLE + "document": (".docx", OFFICE + "wordprocessingml.document"),
    GOOGLE + "spreadsheet": (".xlsx", OFFICE + "spreadsheetml.sheet"),
    GOOGLE + "presentation": (".pptx", OFFICE + "presentationml.presentation"),
    GOOGLE + "drawing": (".pdf", "application/pdf"),
}


def display_name(name):
    return "".join("_" if unicodedata.category(c) in ("Cc", "Cf", "Cs") else c for c in name)


def local_name(item):
    name = display_name(item["name"]).replace("/", "_").replace("\\", "_").strip(" .")
    name = name or "Untitled"
    suffix = EXPORTS.get(item["mimeType"], ("", None))[0]
    if suffix and not name.lower().endswith(suffix):
        name += suffix
    ext = Path(name).suffix
    if len(ext.encode()) > 30:
        ext = ""
    # Leave room for a uniqueness suffix, including for long UTF-8 filenames.
    return name.removesuffix(ext).encode()[:190].decode("utf8", "ignore") + ext


def revision(item):
    digest = item.get("md5Checksum", "")
    if re.fullmatch("[0-9a-f]{32}", digest):
        return "md5:" + digest
    if item.get("version"):
        return "version:" + str(item["version"])
    return ""


def connected(cfg):
    current = rt.read(rt.CONFIG)
    return rt.can_browse(current) and rt.can_edit(current) == rt.can_edit(cfg) and all(
        current.get(name) == cfg[name] for name in ("key", "user_id", "root_id", "client_id"))


def downloads(cfg):
    account = hashlib.sha256(cfg["user_id"].encode()).hexdigest()[:10]
    return Path.home() / "Downloads" / ("DriveDrop Demo" if rt.REHEARSAL else "DriveDrop") / ("Account " + account)


def ensure_downloads(cfg):
    root = downloads(cfg)
    # The auto-upload tree must never contain the cache, even via a symlink.
    for path in (root.parents[1], root.parent, root):
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink() or not path.is_dir():
            raise ItemError("Use a regular Downloads folder to keep local copies separate from uploads.")
    if root.resolve().is_relative_to(rt.FOLDER):
        raise ItemError("Move your Downloads folder outside DriveDrop.")
    return root


@dataclass(frozen=True)
class Entry:
    item: dict
    local: Path | None = None
    downloaded: bool = False
    synced: bool = False

    @property
    def folder(self):
        return self.item["mimeType"] == FOLDER or (
            self.item["mimeType"] == SHORTCUT and
            self.item.get("shortcutDetails", {}).get("targetMimeType") == FOLDER)

    @property
    def name(self):
        return display_name(self.item["name"])


def entry_for(journal, cfg, item, backing=None):
    ident = item["id"]
    if item["mimeType"] == SHORTCUT:
        ident = item.get("shortcutDetails", {}).get("targetId", ident)
    row = journal.db.execute("SELECT path,signature,revision,downloaded FROM copies WHERE id=?",
                             (ident,)).fetchone()
    if not row:
        return Entry(item)
    name, sig, rev, downloaded = row
    root = downloads(cfg) if downloaded else rt.FOLDER
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        return Entry(item)
    path = root / relative
    try:
        if not downloaded and backing is not None:
            # The daemon must never resolve the path through its own mount.
            info = backing.stat(relative.parts)
        else:
            if path.resolve(strict=True) != path:
                return Entry(item)
            info = path.lstat()
    except (OSError, RuntimeError):
        return Entry(item)
    if not stat.S_ISREG(info.st_mode):
        return Entry(item)
    # A shortcut's own version is unrelated to its target's revision.
    current = bool(rev and rev == revision(item) and signature(info) == sig
                   and item["mimeType"] != SHORTCUT)
    return Entry(item, path, bool(downloaded), current)


class Progress:
    def __init__(self, file, total, report, cancel):
        self.file, self.total, self.report, self.cancel = file, total, report, cancel
        self.count = 0

    def check(self):
        if self.cancel and self.cancel.is_set():
            raise ItemError("Download canceled.")

    def write(self, data):
        self.check()
        written = self.file.write(data)
        self.count += written
        self.report(self.count, self.total)
        return written


@contextmanager
def _directory(path):
    fd = os.open(path, DIR_FLAGS)
    try:
        yield fd
    finally:
        os.close(fd)


def _download(drive, item, cfg, journal, report, cancel):
    kind = item["mimeType"]
    export = EXPORTS.get(kind)
    rev = revision(item)
    if not rev:
        raise ItemError("Drive could not confirm a revision. Open the file on Google Drive.")
    root = ensure_downloads(cfg)
    total = int(item["size"]) if not export and item.get("size") is not None else None
    if total is not None and total > shutil.disk_usage(root).free:
        raise ItemError("There isn’t enough space for this file in Downloads.")
    name = local_name(item)
    # Never clobber a previous copy, even if someone edited it outside the app.
    with _directory(root) as fd:
        temp = ".drivedrop-" + os.urandom(16).hex() + ".part"
        with os.fdopen(os.open(temp, os.O_EXCL | os.O_RDWR | os.O_CREAT, 0o600, dir_fd=fd), "w+b") as file:
            try:
                progress = Progress(file, total, report, cancel)
                progress.check()
                if export:
                    drive.export(item["id"], export[1], progress)
                else:
                    drive.download(item["id"], progress)
                progress.check()
                file.flush()
                os.fsync(file.fileno())
                if total is not None and file.tell() != total:
                    raise ItemError("The download was incomplete. Try again.")
                digest = checksum(file)
                if rev.startswith("md5:"):
                    if rev != "md5:" + digest:
                        raise ItemError("The downloaded bytes differ from Drive. Refresh and try again.")
                elif revision(drive.info(item["id"])) != rev:
                    raise ItemError("This file changed while downloading. Refresh and try again.")
                progress.check()
                if not connected(cfg):
                    raise ItemError("The connected account changed. Reopen DriveDrop.")
                for index in range(1000):
                    dest = name if not index else alternate(name, digest, index)
                    try:
                        os.link(temp, dest, src_dir_fd=fd, dst_dir_fd=fd)
                        break
                    except FileExistsError:
                        continue
                else:
                    raise ItemError("Too many downloads with the same name.")
            finally:
                os.unlink(temp, dir_fd=fd)
            sig = signature(os.fstat(file.fileno()))
            journal.remember_copy(item["id"], dest, sig, rev, True)
    return entry_for(journal, cfg, item)


class Browser:
    """One authenticated session per window, used by one background task at a time."""
    def __init__(self, cfg, backing=None):
        self.cfg = cfg
        self.backing = backing
        self.drive = None

    def session(self):
        if not rt.can_browse(self.cfg):
            raise rt.SetupError("Browsing existing files requires Drive read access.")
        if not connected(self.cfg):
            raise rt.SetupError("The connected account changed. Reopen DriveDrop.")
        if not self.drive:
            self.drive = rt.open_session(self.cfg)
        return self.drive

    def close(self):
        if self.drive:
            self.drive.close()
            self.drive = None

    def listing(self, parent="root", drive_id=None):
        items = self.session().browse(parent, drive_id)
        if not connected(self.cfg):
            raise rt.SetupError("The connected account changed. Reopen DriveDrop.")
        with closing(Journal(rt.journal_path(self.cfg))) as journal:
            entries = [entry_for(journal, self.cfg, item, self.backing) for item in items]
        return sorted(entries, key=lambda e: (not e.folder, e.name.casefold(), e.item["id"]))

    def open(self, entry, report=lambda *args: None, cancel=None, *, writing=False):
        from . import edits
        drive = self.session()
        item = entry.item
        if item["mimeType"] == SHORTCUT:
            target = item.get("shortcutDetails", {}).get("targetId")
            if not target:
                raise ItemError("This Google Drive shortcut is broken.")
            item = drive.info(target)
        elif not entry.folder:
            # Check the latest remote revision before reusing a local download.
            item = drive.info(item["id"])
        if not connected(self.cfg):
            raise rt.SetupError("The connected account changed. Reopen DriveDrop.")
        kind = item["mimeType"]
        if kind == FOLDER:
            return Entry(item)
        if (kind.startswith(GOOGLE) and kind not in EXPORTS or
                item.get("capabilities", {}).get("canDownload") is False):
            return Entry(item)  # UI offers Google's own viewer.
        if item.get("trashed"):
            raise ItemError("Restore this file from Google Drive trash before opening it.")
        writable = (entry.item["mimeType"] != SHORTCUT and edits.editable(self.cfg, item))
        if writing and not writable:
            raise ItemError("This file is read-only.")
        with closing(Journal(rt.journal_path(self.cfg))) as journal, \
                (rt.journal_path(self.cfg).with_suffix(".downloads.lock")).open("a") as lock:
            # The GTK viewer and the mount may open the same file at once.
            fcntl.flock(lock, fcntl.LOCK_EX)
            present = entry_for(journal, self.cfg, item, self.backing)
            linked = journal.linked(item["id"])
            if linked and present.local:
                path, sig, rev, downloaded, _ = linked
                if not writing and rev != revision(item):
                    # Re-open a clean copy at the current remote revision. A save
                    # must retain the editor's baseline for conflict detection.
                    if downloaded or self.backing:
                        with edits.storage(self.cfg, downloaded, self.backing) as files:
                            if signature(files.stat(Path(path).parts)) == sig:
                                edits.refresh(self.cfg, drive, journal, item, linked, files)
                                present = entry_for(journal, self.cfg, item, self.backing)
                    else:
                        rt.wake()
                return present  # Never discard local work, even during a conflict.
            if linked:
                if not linked[3]:
                    raise ItemError("The original local upload is unavailable. Check your DriveDrop folder.")
                journal.db.execute("DELETE FROM edits WHERE id=?", (item["id"],))
            if not present.synced:
                present = _download(drive, item, self.cfg, journal, report, cancel)
            if writable and present.synced:
                journal.bind(item["id"])
                journal.locate(item, initial=True)
                if not journal.linked(item["id"]):
                    raise ItemError("Two files share this path. Reopen the file in Google Drive.")
            return present
