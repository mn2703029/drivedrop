# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Reconcile verified locations by Drive ID. Missing paths never mean trash."""
from contextlib import contextmanager, ExitStack
import errno
import fcntl
import os
from pathlib import Path
import stat
import time

from . import browser, edits, runtime as rt
from .drive import FOLDER, ItemError, RevisionConflict
from .sync import allowed, alternate, checksum, signature, SyncError


def position(item):
    parents = item.get("parents", [])
    if len(parents) == 1:
        return item["name"], parents[0]
    return None


def connected(cfg):
    return (rt.can_edit(cfg) and browser.connected(cfg)
            and not rt.read(rt.CONFIG).get("paused", True))


def ordinary(item):
    return (not item["mimeType"].startswith(browser.GOOGLE)
            and browser.revision(item).startswith("md5:"))


def signal():
    (rt.STATE / "places").touch(mode=0o600)
    (rt.STATE / "emblems").touch(mode=0o600)


def _exists(files, parts):
    try:
        files.stat(parts)
        return True
    except FileNotFoundError:
        return False


def _unused(files, prefix, name):
    for index in range(1000):
        candidate = name if not index else alternate(name, os.urandom(4).hex(), index)
        result = (*prefix, candidate)
        if not _exists(files, result):
            return result
    raise ItemError("Too many local files have the same name.")


def _parents(files, parts):
    for n in range(1, len(parts) + 1):
        path = parts[:n]
        if not allowed(path[-1]):
            raise ItemError("This Drive folder cannot be represented safely here.")
        try:
            files.mkdir(path, 0o700)
        except FileExistsError:
            if not stat.S_ISDIR(files.stat(path).st_mode):
                raise ItemError("A file is in the way of the destination folder.")


def _finish(db, ident, row, target, downloaded, name, parent, trashed, sig):
    """Commit all path indexes together. No content revision is changed here."""
    db.db.execute("BEGIN IMMEDIATE")
    try:
        if db.linked(ident) != row:
            raise ItemError("The linked copy changed during the move.")
        if not row[3]:
            db.db.execute("DELETE FROM local WHERE path=?", (row[0],))
        if trashed:
            for table in ("edits", "copies", "locations"):
                db.db.execute(f"DELETE FROM {table} WHERE id=?", (ident,))
        else:
            db.db.execute("UPDATE copies SET path=?,downloaded=?,signature=? WHERE id=?",
                          (target, downloaded, sig, ident))
            db.db.execute("""UPDATE edits SET path=?,downloaded=?,generation=generation+1
                             WHERE id=?""", (target, downloaded, ident))
            db.db.execute("INSERT OR REPLACE INTO locations VALUES(?,?,?)", (ident, name, parent))
            if not downloaded:
                db.db.execute("INSERT INTO local VALUES(?,?,?)",
                              (target, sig, row[2].removeprefix("md5:")))
        db.db.execute("DELETE FROM moving WHERE id=?", (ident,))
        db.db.execute("COMMIT")
    except BaseException:
        db.db.execute("ROLLBACK")
        raise
    signal()


def recover(cfg, db, local):
    """Finish an interrupted no-replace rename before scanning for new uploads."""
    pending = db.db.execute("SELECT * FROM moving").fetchall()
    for ident, target, downloaded, name, parent, trashed in pending:
        row = db.linked(ident)
        error = SyncError("A local move was interrupted. Check both copies of " + target + ".")
        if not row:
            raise error
        with edits.storage(cfg, row[3], local) as src, edits.storage(cfg, downloaded, local) as dst:
            before, after = Path(row[0]).parts, Path(target).parts
            if _exists(src, before):
                if signature(src.stat(before)) != row[1]:
                    raise error
                # Still at source. The next metadata check will see the new location.
                db.db.execute("DELETE FROM moving WHERE id=?", (ident,))
                continue
            if not _exists(dst, after):
                raise error
            with os.fdopen(dst.open(after, os.O_RDONLY), "rb") as current:
                fcntl.flock(current, fcntl.LOCK_EX | fcntl.LOCK_NB)
                sig = signature(os.fstat(current.fileno()))
                if (sig.rsplit("-", 1)[0] != row[1].rsplit("-", 1)[0]
                        or "md5:" + checksum(current) != row[2] or signature(dst.stat(after)) != sig):
                    raise error
                _finish(db, ident, row, target, downloaded, name, parent, trashed, sig)


@contextmanager
def plan(cfg, db, local, item, dest=None, *, trash=False, rename_source=None):
    """Pin a clean copy and check its destination before making a Google request.

    dest is a path in the upload tree. None means the on-demand Drive view.
    The yielded callback runs only after Google confirms the change.
    """
    ident = item["id"]
    row = db.linked(ident)
    if not row:
        def online_only(result):
            if trash:
                db.db.execute("DELETE FROM locations WHERE id=?", (ident,))
                db.db.execute("DELETE FROM copies WHERE id=?", (ident,))
            else:
                db.locate(result)
            signal()
        yield online_only
        return

    path, _, _, downloaded, _ = row
    with ExitStack() as stack:
        src = stack.enter_context(edits.storage(cfg, downloaded, local))
        before = Path(path).parts
        file = stack.enter_context(os.fdopen(src.open(before, os.O_RDONLY), "rb"))
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def pin():
            nonlocal row
            last = row[1]
            info = os.fstat(file.fileno())
            sig = signature(info)
            dirty = ItemError("Unsynced local changes. Finish saving before moving or deleting this file.")
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or signature(src.stat(before)) != sig:
                raise dirty
            if sig != last:
                # Files may finish setting timestamps or permissions after upload.
                # Only accept the very same device, inode, size and verified bytes.
                if (not rename_source or trash or rename_source["id"] != ident
                        or sig.split("-", 3)[:3] != last.split("-", 3)[:3]
                        or browser.revision(rename_source) != row[2]
                        or "md5:" + checksum(file) != row[2]
                        or signature(os.fstat(file.fileno())) != sig or signature(src.stat(before)) != sig):
                    raise dirty
                # Rename recovery needs the new signature at the original path.
                edits.confirm(db, rename_source, row, sig)
                row = db.linked(ident)
            return info

        info = pin()
        in_cache = bool(trash or downloaded or dest is None)
        dst = stack.enter_context(edits.storage(cfg, in_cache, local))
        if trash:
            _parents(dst, ("Removed",))
            after = _unused(dst, ("Removed",), before[-1])
        elif in_cache:
            old = db.position(ident)
            if downloaded and ((old and old[0] == item["name"]) or before[-1] == browser.local_name(item)):
                after = before
            else:
                after = _unused(dst, (), browser.local_name(item))
        else:
            after = dest
            if not after or not all(allowed(part) for part in after):
                raise ItemError("Choose a visible file name that can be used safely.")
            _parents(dst, after[:-1])
            if before != after and (_exists(dst, after) or db.bound("/".join(after))
                                    or db.local("/".join(after))):
                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST))
        if os.fstat(dst.root_fd).st_dev != info.st_dev:
            raise ItemError("The download and upload folders are on different filesystems.")

        def apply(result):
            if db.linked(ident) != row:
                raise ItemError("Local changes were detected. Your copy was kept.")
            # An existing descriptor can set metadata while Drive is responding.
            current = pin()
            if in_cache == bool(downloaded) and before == after and not trash:
                db.locate(result)
                signal()
                return
            name, parent = position(result) or (result["name"], "")
            target = "/".join(after)
            db.db.execute("INSERT INTO moving VALUES(?,?,?,?,?,?)",
                          (ident, target, in_cache, name, parent, trash))
            try:
                src.transfer(before, dst, after, current)
            except OSError:
                db.db.execute("DELETE FROM moving WHERE id=?", (ident,))
                raise
            sig = signature(os.fstat(file.fileno()))
            _finish(db, ident, row, target, in_cache, name, parent, trash, sig)
        yield apply


def incoming(worker, item, row):
    """Reflect an explicit change from Google, never an absence from a list."""
    db, cfg = worker.db, worker.cfg
    ident = item["id"]
    old = db.position(ident)
    new = position(item)
    if not item.get("trashed") and (not old or not new or old == new):
        if not old and new:
            db.locate(item)
        return False
    # A worker snapshot may predate a rename that the mount just completed.
    item = worker.drive.info(ident)
    if item.get("id") != ident or not ordinary(item) or not connected(cfg):
        raise ItemError("Cannot confirm this file’s identity. Your local copy was kept.")
    trash = item.get("trashed") is True
    new = position(item)
    if not trash and (not new or old == new):
        return True
    dest = None
    if not trash and not row[3]:
        name, parent = new
        if old and old[1] == parent:
            dest = (*Path(row[0]).parts[:-1], name)
        else:
            for folder, folder_id in worker.exchange.dirs.items():
                if folder_id == parent:
                    if any(folder[:len(dup)] == dup for dup in worker.exchange.ambiguous):
                        raise ItemError("Several Drive folders match the new location. Your copy was kept.")
                    dest = (*folder, name)
                    break
    with plan(cfg, db, worker.local, item, dest, trash=trash) as apply:
        apply(item)
    worker.exchange.report("Trashed" if trash else "Moved", row[0] if trash else item["name"])
    worker.exchange.confirmations_changed = True
    if not trash and browser.revision(item) != row[2]:
        worker.exchange.waiting += 1
    return True


def desktop_trash(parts):
    """A GIO trash operation is a rename into this user's mount-local Trash."""
    return ((len(parts) == 3 and parts[:2] == (f".Trash-{os.getuid()}", "files")) or
            (len(parts) == 4 and parts[:3] == (".Trash", str(os.getuid()), "files")))


def trash_info(parts):
    return (len(parts) >= 3 and parts[-2] == "info" and parts[-1].endswith(".trashinfo")
            and desktop_trash((*parts[:-2], "files", parts[-1])))


def _require(condition, code=errno.EROFS):
    if not condition:
        raise OSError(code, os.strerror(code))


def _destination(fs, db, drive, src, dest, item, local, row):
    """Resolve the *actual* destination parent, including a local upload subfolder."""
    name = dest[-1]
    _require(allowed(name) and browser.local_name(dict(item, name=name)) == name, errno.EINVAL)
    _require(not fs._local(dest), errno.EEXIST)
    existing = fs._children(dest[:-1]).get(name)
    _require(not existing, errno.EEXIST)
    parent = None
    target = None
    if src[:-1] == dest[:-1]:
        if row and not row[3]:
            target = (*Path(row[0]).parts[:-1], name)
    elif not dest[:-1]:
        if local:
            parent = fs.cfg["root_id"]
            target = dest
        else:
            parent = drive.root_id()
    else:
        # The same folder must stay linked even if another machine renames
        # it and creates a replacement with the previous name.
        from .folders import parent_for
        folder = parent_for(fs, db, dest[:-1])
        _require(folder.get("driveId") == item.get("driveId"), errno.EPERM)
        parent = folder["id"]
        if row and not row[3] and fs._local(dest[:-1]):
            target = dest
    if parent is None:
        sibling_parent = item["parents"][0]
    else:
        sibling_parent = parent
    if sibling_parent != item["parents"][0]:
        _require(item["capabilities"].get("canMoveItemWithinDrive") is True)
    if name != item["name"]:
        _require(item["capabilities"].get("canRename") is True)
    siblings = drive.browse(sibling_parent, item.get("driveId"))
    for sibling in siblings:
        if sibling["id"] != item["id"] and not sibling.get("trashed"):
            _require(browser.local_name(sibling) != name, errno.EEXIST)
    return name, parent, target


def change(fs, db, src, dest=None):
    """Handle one explicit mount operation. False means an unlinked local item."""
    local = fs._local(src)
    if not rt.can_edit(fs.cfg) or src in fs.scratch:
        return False
    original = None
    if local:
        path = "/".join(src)
        if stat.S_ISDIR(local.st_mode):
            # A directory rename would otherwise present the entire subtree
            # as new uploads and leave the originals behind.
            if dest and db.db.execute("""SELECT 1 FROM copies WHERE downloaded=0
                    AND substr(path,1,length(?)+1)=?||'/' LIMIT 1""", (path, path)).fetchone():
                _require(False)
            _require(not db.overlay(src))
            return False
        bound = db.bound(path)
        if not bound:
            # During migration the previous version may have recorded the
            # upload, but the worker has not linked it for editing yet.
            _require(not db.local(path) and not db.reserved(path), errno.EBUSY)
            return False
        ident = bound[0]
    else:
        entry = fs._remote(src)
        original = entry.item
        _require(ordinary(original) and not entry.folder and original.get("capabilities"))
        ident = original["id"]
    _require(connected(fs.cfg), errno.ESTALE)
    _require(not db.db.execute("SELECT 1 FROM moving LIMIT 1").fetchone(), errno.EBUSY)
    fs._identity(src, ident)
    observed = fs.observed.get(src)
    _require(not observed or observed[0] == ident, errno.ESTALE)
    row = db.linked(ident)
    if local:
        _require(row and not row[3] and row[0] == path, errno.ESTALE)
    _require(not any(h.writable and (h.parts == src or
                     (h.remote and h.remote.item["id"] == ident))
                     for h in list(fs.handles.values())), errno.EBUSY)
    drive = fs.client.session()
    item = drive.info(ident)
    _require(item["id"] == ident and ordinary(item) and not item.get("trashed")
             and position(item), errno.ESTALE)
    saved = db.position(ident)
    _require(not saved or saved == position(item), errno.ESTALE)
    if original:
        _require(position(item) == position(original) and
                 item.get("driveId") == original.get("driveId"), errno.ESTALE)
        if not row:
            _require(browser.revision(original) == browser.revision(item) and
                     original.get("version") == item.get("version"), errno.ESTALE)
    if row:
        _require(row[2] == browser.revision(item), errno.ESTALE)
    trash = dest is None or desktop_trash(dest)
    rename = bool(row and not trash and src[:-1] == dest[:-1])
    for attempt in range(2):
        caps = item.get("capabilities", {})
        if trash:
            _require(caps.get("canTrash") is True)
            name, parent, target = item["name"], None, None
        else:
            _require(caps)
            name, parent, target = _destination(fs, db, drive, src, dest, item, local, row)
        expected = dict(item, name=name)
        if parent:
            expected["parents"] = [parent]
        with plan(fs.cfg, db, fs.local, expected, target, trash=trash,
                  rename_source=item if rename else None) as apply:
            _require(connected(fs.cfg), errno.ESTALE)
            try:
                result = drive.trash(item) if trash else drive.relocate(item, name, parent)
            except RevisionConflict:
                if attempt or not rename:
                    raise
                # A post-upload version change can race the folder listing.
                # Recheck the original, then repeat all destination and local checks.
                fresh = drive.info(ident)
                fields = ("id", "name", "parents", "driveId", "mimeType", "md5Checksum")
                if (any(fresh.get(k) != item.get(k) for k in fields)
                        or fresh.get("trashed") or not fresh.get("version")
                        or (item.get("etag") and not fresh.get("etag"))
                        or fresh.get("capabilities", {}).get("canRename") is not True):
                    raise
                item = fresh
                continue
            _require(result.get("id") == ident and bool(result.get("trashed")) == trash
                     and (trash or position(result) == position(expected))
                     and browser.revision(result) == browser.revision(item), errno.EIO)
            apply(result)
        break
    action = "Trashed" if trash else ("Moved" if parent else "Renamed")
    db.db.execute("INSERT INTO activity VALUES(?,?,?)", (action, name, time.time()))
    return True
