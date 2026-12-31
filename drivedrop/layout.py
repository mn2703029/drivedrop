# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Group previous uploads under their real My Drive parent before mounting.

No remote writes. Keep the account journal so a path change cannot turn an
earlier upload into a new file. Recovery identifies directories by inode.
"""
import json
import os
import re
import stat

from . import changes, folders, runtime as rt
from .backing import Backing
from .drive import FOLDER, ItemError
from .sync import SyncError, allowed, checksum, signature

_RESTORE = ("Restore the original DriveDrop folder to the top level of My Drive "
            "before updating this computer. Local uploads are on hold.")
_CHANGED = ("The local folder changed during the upgrade. Close files in DriveDrop "
            "and check the earlier uploads before retrying.")


def _check(ok):
    if not ok:
        raise SyncError(_CHANGED)


def _previous(drive, previous, root):
    try:
        item = drive.info(previous)
    except ItemError:
        raise SyncError(_RESTORE) from None
    if (item.get("id") != previous or item.get("mimeType") != FOLDER
            or item.get("trashed") or item.get("driveId") or item.get("parents") != [root]
            or item.get("appProperties", {}).get("drivedrop") != "root"
            or not folders._safe_name(item["name"])):
        raise SyncError(_RESTORE)
    return item


def _visible(local):
    return sorted(n for n in local.names(()) if allowed(n))


def _check_bound_files(db, local):
    """A replacement made before mounting has no verified editor save operation."""
    # A previous attempt may already have moved some entries to the staging
    # directory, or published it under the old upload folder's name.
    pending = db.db.execute("SELECT name,stage FROM root_upgrade WHERE done=0 AND name!=''").fetchone()
    prefix, stage, staged = (), "", set()
    if pending:
        name, stage = pending
        if changes._exists(local, (stage,)):
            staged = set(local.names((stage,)))
        else:
            prefix = (name,)
    for path, saved, digest in db.db.execute("SELECT path,signature,digest FROM local"):
        parts = tuple(path.split("/"))
        if not all(allowed(part) for part in parts):
            continue
        parts = (stage, *parts) if parts[0] in staged else (*prefix, *parts)
        try:
            info = local.stat(parts)
        except FileNotFoundError:
            continue  # An absent copy will be detached by the normal scan.
        if saved and saved.split("-", 2)[:2] == [str(info.st_dev), str(info.st_ino)]:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            with os.fdopen(local.open(parts, os.O_RDONLY), "rb") as src:
                if (checksum(src) == digest and signature(os.fstat(src.fileno())) == signature(info)
                        and signature(local.stat(parts)) == signature(info)):
                    continue
        relative = "/".join(parts)
        raise SyncError(f"Uploads are on hold because “{relative}” was replaced. "
                        "Move the replacement outside DriveDrop, then choose Sync Now. "
                        "After the upgrade, open the original in DriveDrop to apply any edits.")


def _start(db, local, drive, previous, root):
    names = _visible(local)
    stage, stamp, name = "", "", ""
    if names:
        name = _previous(drive, previous, root)["name"]
        stage = ".drivedrop-layout-" + os.urandom(16).hex()
        local.mkdir((stage,), 0o700)
        stamp = folders._stamp(local.stat((stage,)))
    entries = {n: signature(local.stat((n,))) for n in names}
    db.db.execute("INSERT INTO root_upgrade VALUES(1,?,?,?,?,?,?,0)",
                  (previous, root, name, stage, stamp, json.dumps(entries)))


def _arrange(local, name, stage, stamp, entries):
    _check(folders._safe_name(name) and re.fullmatch(r"\.drivedrop-layout-[0-9a-f]{32}", stage))
    if changes._exists(local, (stage,)):
        _check(folders._stamp(local.stat((stage,))) == stamp)
        for child, saved in entries.items():
            _check(allowed(child))
            before, after = (child,), (stage, child)
            if changes._exists(local, before):
                _check(signature(local.stat(before)).split("-")[:2] == saved.split("-")[:2])
                local.rename(before, after)  # renameat2 with RENAME_NOREPLACE
            _check(signature(local.stat(after)).split("-")[:2] == saved.split("-")[:2])
        _check(not _visible(local))
        local.rename((stage,), (name,))
    _check(_visible(local) == [name] and folders._stamp(local.stat((name,))) == stamp)
    _check(set(local.names((name,))) == set(entries))
    for child, saved in entries.items():
        _check(signature(local.stat((name, child))).split("-")[:2] == saved.split("-")[:2])
    os.fsync(local.root_fd)


def _commit(db, local, name, previous, root):
    conn = db.db
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Temporarily use a leading slash to avoid collisions when a child
        # already has the same name as the former upload folder.
        for table in ("local", "copies", "edits", "overlays", "new_folders", "reservations"):
            # Scratch aliases stay at the hidden root, even if a pending
            # upload committed just before an interrupted cache transition.
            where = " WHERE path NOT IN (SELECT alias FROM scratch)"
            if table in ("edits", "copies"):
                where += " AND downloaded=0"
            if name:
                conn.execute(f"UPDATE {table} SET path='/'||path{where}")
                conn.execute(f"UPDATE {table} SET path=?||path{where}", (name,))
            else:
                # No visible files left. Retire old path bindings so a fresh
                # top-level upload can never target an absent earlier copy.
                conn.execute(f"DELETE FROM {table}{where}")
        if name:
            folders._pin(db, previous, local.stat((name,)))
            conn.execute("INSERT INTO overlays VALUES(?,?)", (name, previous))
            conn.execute("INSERT OR REPLACE INTO locations VALUES(?,?,?)", (previous, name, root))
        conn.execute("UPDATE root_upgrade SET done=1, entries='{}'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def upgrade(cfg, db, drive, fd):
    """Run with the worker lock and original directory descriptor, before FUSE."""
    if rt.my_drive(cfg) or not rt.can_edit(cfg):
        return cfg
    previous, root = cfg["root_id"], drive.root_id()
    _check(previous != root and root not in ("root", "shared", "drives"))
    local = Backing(fd)
    with db.serialized():
        _check(changes.connected(cfg))
        db.db.execute("""CREATE TABLE IF NOT EXISTS root_upgrade (
            slot INTEGER PRIMARY KEY CHECK(slot=1), previous TEXT, root TEXT,
            name TEXT, stage TEXT, stamp TEXT, entries TEXT, done INTEGER)""")
        _check_bound_files(db, local)
        if not db.db.execute("SELECT 1 FROM root_upgrade").fetchone():
            changes.recover(cfg, db, local)
            folders.recover(cfg, db, local)
            _start(db, local, drive, previous, root)
        old, new, name, stage, stamp, entries, done = db.db.execute(
            "SELECT previous,root,name,stage,stamp,entries,done FROM root_upgrade").fetchone()
        _check((previous, root) == (old, new))
        if not done:
            if name:
                _check(_previous(drive, previous, root)["name"] == name)
                _arrange(local, name, stage, stamp, json.loads(entries))
            else:
                _check(not _visible(local))
            _commit(db, local, name, previous, root)
        _check(changes.connected(cfg))
        upgraded = dict(cfg, root_id=root, journal_root_id=previous, layout="my-drive")
        rt.write(rt.CONFIG, upgraded)
        return upgraded
