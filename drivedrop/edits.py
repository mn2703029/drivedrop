# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Keep verified, editable copies associated with one immutable Drive ID."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time

from . import browser, runtime as rt, sync
from .backing import Backing
from .drive import ItemError
from .sync import checksum, signature


def editable(cfg, item):
    caps = item.get("capabilities", {})
    return (rt.can_edit(cfg) and not item.get("trashed")
            and not item["mimeType"].startswith(browser.GOOGLE)
            and browser.revision(item).startswith("md5:")
            and caps.get("canDownload") is not False
            and caps.get("canEdit") is True and caps.get("canModifyContent") is True)


@contextmanager
def storage(cfg, downloaded, local):
    if not downloaded:
        if local is None:
            raise ItemError("Reopen the file in Files after DriveDrop finishes syncing.")
        yield local
        return
    root = browser.ensure_downloads(cfg)
    with browser._directory(root) as fd:
        yield Backing(fd)


def confirm(db, item, row, sig, *, pulled=False):
    path, _, _, downloaded, _ = row
    db.db.execute("BEGIN IMMEDIATE")
    try:
        if db.linked(item["id"]) != row:
            raise ItemError("This copy changed. Check it again before saving.")
        if downloaded:
            db.remember_copy(item["id"], path, sig, browser.revision(item), True)
        else:
            db.record(item, path, sig)
        db.db.execute("UPDATE edits SET checked=?,verified=?,generation=generation+? WHERE id=?",
                      (time.time(), time.time(), int(pulled), item["id"]))
        db.db.execute("COMMIT")
    except BaseException:
        db.db.execute("ROLLBACK")
        raise
    (rt.STATE / "emblems").touch(mode=0o600)


def verify(cfg, item, ident, *, allow_trash=False):
    if (item.get("id") != ident or not browser.connected(cfg) or (item.get("trashed") and not allow_trash)
            or not browser.revision(item).startswith("md5:")
            or item["mimeType"].startswith(browser.GOOGLE)
            or item.get("capabilities", {}).get("canDownload") is False):
        raise ItemError("The original Drive file is no longer available for sync. Your copy is safe.")


def refresh(cfg, drive, db, item, row, files):
    """Only replace a clean local copy, under the same lock as mounted writers."""
    path, baseline, old, _, _ = row
    parts = Path(path).parts
    if browser.revision(item) == old:
        return
    verify(cfg, item, item["id"])
    temp = (*parts[:-1], ".drivedrop-" + os.urandom(16).hex() + ".part")
    with os.fdopen(files.create(temp, 0o600), "w+b") as dst:
        try:
            fcntl.flock(dst, fcntl.LOCK_EX)
            drive.download(item["id"], dst)
            dst.flush()
            if checksum(dst) != item["md5Checksum"]:
                raise ItemError("The file changed during download. Will check again.")
            os.fsync(dst.fileno())
            with os.fdopen(files.open(parts, os.O_RDONLY), "rb") as current:
                fcntl.flock(current, fcntl.LOCK_EX | fcntl.LOCK_NB)
                info = os.fstat(current.fileno())
                if (signature(info) != baseline or info.st_nlink != 1
                        or db.linked(item["id"]) != row or not browser.connected(cfg)):
                    raise ItemError("Local changes detected during download. Your changes were kept.")
                os.fchmod(dst.fileno(), info.st_mode & 0o700)
                files.replace(temp, files, parts, info)
                confirm(db, item, row, signature(os.fstat(dst.fileno())), pulled=True)
        finally:
            try:
                files.unlink(temp)
            except FileNotFoundError:
                pass


class Reconciler:
    """Check all local changes, plus a bounded batch of clean, untagged Drive items."""
    def __init__(self, cfg):
        self.cfg = cfg

    def run(self, exchange, fd):
        self.exchange = exchange
        self.db = exchange.journal
        self.local = Backing(fd)
        self.drive = exchange.drive
        self.known = {item["id"]: item for entries in exchange.files.values() for item in entries}
        self.budget = 40
        # An interrupted upload can already have an ID but still live in a
        # private alias. Only staging may send it, after verifying its inode
        # and destination. Normal edits resume once it enters Downloads.
        tracked = self.db.db.execute("""SELECT id,path FROM edits
            WHERE downloaded=1 OR path NOT IN (SELECT alias FROM scratch)
            ORDER BY checked,id""").fetchall()
        for ident, path in tracked:
            parts = Path(path).parts
            if any(parts[:len(root)] == root for root in exchange.conflicts):
                row = self.db.linked(ident)
                if row and not row[3]:
                    continue
            exchange._attempt(self.check, parts, ident)

    def check(self, parts, ident):
        row = self.db.linked(ident)
        if not row or Path(row[0]).parts != parts:
            raise ItemError("The link to the original Drive file needs attention.")
        path, last, rev, downloaded, _ = row
        with storage(self.cfg, downloaded, self.local) as files:
            try:
                info = files.stat(parts)
            except FileNotFoundError:
                # Removing a local copy never removes or recreates the online file.
                if downloaded:
                    self.db.db.execute("DELETE FROM edits WHERE id=? AND path=? AND downloaded=1",
                                       (ident, path))
                else:
                    self.db.detach(path)
                return
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ItemError("Use an ordinary file without hard links to sync changes.")
            if signature(info) != last:
                if time.time() - info.st_ctime < sync.SETTLE:
                    self.exchange.waiting += 1
                    return
                try:
                    self.push(files, parts, ident, row, info)
                except BlockingIOError:
                    self.exchange.waiting += 1
                return
            item = self.known.get(ident)
            if item is None:
                if not self.budget:
                    return
                self.budget -= 1
                self.db.db.execute("UPDATE edits SET checked=? WHERE id=?", (time.time(), ident))
                item = self.drive.info(ident)
            from . import changes
            if item.get("id") != ident:
                raise ItemError("Google Drive did not confirm the original file.")
            if changes.incoming(self, item, row):
                return
            verify(self.cfg, item, ident)
            if browser.revision(item) != rev:
                self.exchange.report("Downloading", path)
                try:
                    refresh(self.cfg, self.drive, self.db, item, row, files)
                except BlockingIOError:
                    self.exchange.waiting += 1
                    return
                self.exchange.got += 1
                self.exchange.report("Downloaded", path)

    def push(self, files, parts, ident, row, info):
        path, _, rev, _, _ = row
        sig = signature(info)
        with tempfile.TemporaryFile(dir=rt.STATE) as staged:
            with os.fdopen(files.open(parts, os.O_RDONLY), "rb") as src:
                fcntl.flock(src, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if signature(os.fstat(src.fileno())) != sig:
                    raise BlockingIOError()
                shutil.copyfileobj(src, staged, 1024 * 1024)
                if (signature(os.fstat(src.fileno())) != sig or staged.tell() != info.st_size
                        or signature(files.stat(parts)) != sig):
                    raise BlockingIOError()
            digest = checksum(staged)
            item = self.drive.info(ident)
            unchanged = "md5:" + digest == rev
            verify(self.cfg, item, ident, allow_trash=unchanged)
            from . import changes
            if self.db.linked(ident) != row or signature(files.stat(parts)) != sig:
                raise BlockingIOError()
            if unchanged:
                # The layout upgrade renames local files, changing ctime. Once
                # the bytes match the baseline, follow a remote move or trash.
                confirm(self.db, dict(item, md5Checksum=digest), row, sig)
                clean = self.db.linked(ident)
                if not changes.incoming(self, item, clean):
                    refresh(self.cfg, self.drive, self.db, item, clean, files)
                return
            old = self.db.position(ident)
            if old and old != changes.position(item):
                raise ItemError("The file moved on Drive while you edited it. Check both copies.")
            remote = item["md5Checksum"]
            if remote == digest:
                # Previous PATCH may have succeeded just before the connection dropped.
                confirm(self.db, item, row, sig)
                return
            if "md5:" + remote != rev:
                raise ItemError("Both copies changed. Your edits are local. Compare with Google Drive before saving again.")
            if not editable(self.cfg, item):
                raise ItemError("You no longer have permission to edit the original. Your changes are local.")
            self.exchange.report("Uploading", path)
            updated = self.drive.update(ident, staged, info.st_size, item["mimeType"], remote, digest, item)
            if updated.get("id") != ident or updated.get("md5Checksum") != digest:
                raise ItemError("Drive could not confirm your edit. Your changes are local.")
            # Record precisely what we sent. A newer save during the PATCH stays dirty.
            confirm(self.db, updated, row, sig)
            self.exchange.sent += 1
            self.exchange.report("Uploaded", path)
