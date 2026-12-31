# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Durable, account-specific queue for files dropped into online directories."""
from contextlib import closing
import errno
import fcntl
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time

from . import browser, changes, edits, folders, runtime as rt, sync
from .drive import ItemError
from .sync import Journal, signature, checksum

ALIAS = re.compile(r"\.drivedrop-editor-[0-9a-f]{32}\.part")


def pin(db, alias, info, *, replaced=False):
    """Only a successful mounted editor save may change a staged file's inode."""
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ItemError("This pending upload is no longer a regular file.")
    stamp = f"{info.st_dev}-{info.st_ino}"
    if replaced:
        db.db.execute("INSERT OR REPLACE INTO scratch_pins VALUES(?,?)", (alias, stamp))
        return
    # Legacy journals have no pins. Remember their first observed identity.
    db.db.execute("INSERT OR IGNORE INTO scratch_pins VALUES(?,?)", (alias, stamp))
    if db.db.execute("SELECT stamp FROM scratch_pins WHERE alias=?", (alias,)).fetchone() != (stamp,):
        raise ItemError("The pending file was replaced. Check both copies before syncing.")


def require_uncommitted(db, source):
    if db.reserved(source) or db.db.execute(
            "SELECT 1 FROM pending_uploads WHERE alias=? AND ident IS NOT NULL", (source,)).fetchone():
        raise OSError(errno.EBUSY, os.strerror(errno.EBUSY))


def reserve(fs, parts, alias, db):
    if not folders._safe_name(parts[-1]):
        raise OSError(errno.EROFS, os.strerror(errno.EROFS))
    parent = folders.parent_for(fs, db, parts[:-1])
    folders._free(fs.client.session(), parent, parts[-1])
    route = folders.route(fs.client.session(), parent)
    db.db.execute("INSERT INTO pending_uploads(alias,parent,name,tagged,route) VALUES(?,?,?,?,?)",
                  (alias, parent["id"], parts[-1], folders._tagged(fs.cfg, parent), route))


def begin(fs, parts):
    alias = ".drivedrop-editor-" + os.urandom(16).hex() + ".part"
    with closing(Journal(rt.journal_path(fs.cfg))) as db, db.serialized(interactive=True):
        fd = fs.local.create((alias,), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            db.db.execute("BEGIN IMMEDIATE")
            if not sync.editor_temporary(parts[-1]):
                reserve(fs, parts, alias, db)
            db.db.execute("INSERT INTO scratch VALUES(?,?)", ("/" + "/".join(parts), alias))
            pin(db, alias, os.fstat(fd))
            db.db.execute("COMMIT")
            fs.scratch[parts] = (alias,)
            return fd
        except BaseException:
            os.close(fd)
            fs.local.unlink((alias,))
            raise


def redirect(fs, db, src, dest):
    """Editors and file managers may publish a new file by renaming a temporary."""
    if src not in fs.scratch:
        return False
    alias, = fs.scratch[src]
    require_uncommitted(db, alias)
    pin(db, alias, fs.local.stat((alias,)))
    if not dest or fs._local(dest[:-1]):
        # The caller removes the queue row only after the local move succeeds.
        return False
    if fs._local(dest) or dest[-1] in fs._children(dest[:-1]):
        raise OSError(errno.EEXIST, os.strerror(errno.EEXIST))
    db.db.execute("BEGIN IMMEDIATE")
    try:
        db.db.execute("DELETE FROM pending_uploads WHERE alias=?", (alias,))
        if not sync.editor_temporary(dest[-1]):
            reserve(fs, dest, alias, db)
        db.db.execute("UPDATE scratch SET path=? WHERE alias=?", ("/" + "/".join(dest), alias))
        db.db.execute("COMMIT")
    except BaseException:
        db.db.execute("ROLLBACK")
        raise
    fs.scratch[dest] = fs.scratch.pop(src)
    return True


def _done(db, alias):
    db.db.execute("DELETE FROM pending_uploads WHERE alias=?", (alias,))
    db.db.execute("DELETE FROM scratch WHERE alias=?", (alias,))
    changes.signal()


def transfer(exchange, path, folder, name, siblings, staged, info, digest, *,
             tagged, virtual=False, ident=None, sent=None):
    """Keep the original ID across unconfirmed creates and subsequent edits.

    An earlier transfer may have committed even if the worker never got its
    response. Only replace bytes matching a recorded attempt on that exact ID.
    """
    db, drive, cfg = exchange.journal, exchange.drive, exchange.edits.cfg
    parent = folder["id"]
    parts = Path(path).parts
    stamp = f"{info.st_dev}-{info.st_ino}"
    saved = db.reserved(path)
    if saved:
        # A virtual editor save can atomically replace its private scratch
        # file. The durable alias is the identity in that case.
        if (saved.parent != parent or saved.name != name or
                (saved.ident != ident if virtual else saved.stamp != stamp)):
            raise ItemError("The pending file or its destination changed. Check both copies.")
        ident, sent = saved.ident, saved.digest
    if any(i["id"] != ident and (not virtual or browser.local_name(i) == name)
           for i in siblings):
        raise ItemError("A different file already has that name on Drive. Your local file is safe.")
    if (info.st_nlink != 1 or signature(exchange.backing.stat(parts)) != signature(info)
            or not changes.connected(cfg)):
        raise ItemError("Cannot confirm this pending upload. Your local file was kept.")
    known = None
    if ident:
        # A newly committed file can be absent from an older folder listing.
        # A moved file must also be detected before attempting another write.
        try:
            known = drive.info(ident)
        except ItemError:
            if any(i["id"] == ident for i in siblings):
                raise
            # The original request might never have reached Drive. Retrying
            # a create with the same generated ID cannot replace any file.
    ident = ident or drive.new_id()
    bound = db.linked(ident)
    if bound and (bound[0] != path or bound[3]):
        raise ItemError("This file is already linked to a different copy. Check both versions.")

    def verified(item):
        if (item.get("id") != ident or changes.position(item) != (name, parent)
                or item.get("trashed") is not False or item.get("driveId") != folder.get("driveId")
                or item.get("appProperties", {}).get("drivedrop") != ("item" if tagged else None)
                or not changes.ordinary(item)):
            raise ItemError("Cannot verify the original upload. Check its location on Drive.")
        return item["md5Checksum"]

    prior = saved.prior if saved and saved.digest == digest else sent
    if known:
        prior = verified(known)
        if prior not in (sent, saved.prior if saved else None):
            raise ItemError("This file also changed on Drive. Check both versions.")
        if prior != digest and not edits.editable(cfg, known):
            raise ItemError("Drive no longer permits this edit. Your changes are local.")
    if prior != digest or not known:
        # Save both possible outcomes of this single write before sending
        # anything. A second lost reply must also be recoverable.
        db.db.execute("BEGIN IMMEDIATE")
        try:
            db.db.execute("""INSERT INTO reservations VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET digest=excluded.digest,prior=excluded.prior""",
                (path, ident, parent, name, stamp, digest, prior))
            if virtual:
                db.db.execute("UPDATE pending_uploads SET ident=?,digest=? WHERE alias=?",
                              (ident, digest, path))
            db.db.execute("COMMIT")
        except BaseException:
            db.db.execute("ROLLBACK")
            raise
        if known:
            known = drive.update(ident, staged, info.st_size, known["mimeType"], prior, digest, known)
        else:
            known = drive.upload_to(folder, name, staged, info.st_size, tagged=tagged, ident=ident)
    if (verified(known) != digest or signature(exchange.backing.stat(parts)) != signature(info)
            or not changes.connected(cfg)):
        raise ItemError("The uploaded file could not be verified. The original is safe.")
    db.db.execute("BEGIN IMMEDIATE")
    try:
        db.record(known, path, signature(info))
        db.bind(ident)
        db.db.execute("DELETE FROM reservations WHERE path=?", (path,))
        db.db.execute("COMMIT")
    except BaseException:
        db.db.execute("ROLLBACK")
        raise
    return known


def _send(path, exchange, alias):
    db, local = exchange.journal, exchange.backing
    cfg, drive = exchange.edits.cfg, exchange.drive
    job = db.db.execute("""SELECT parent,name,tagged,ident,digest,route FROM pending_uploads
                           WHERE alias=?""", (alias,)).fetchone()
    if not job:
        return
    parent, name, tagged, ident, sent, route = job
    if not changes.connected(cfg) or not ALIAS.fullmatch(alias) or not sync.allowed(name):
        raise ItemError("Cannot confirm this pending upload.")
    if ident and (bound := db.linked(ident)) and bound[3]:
        if changes._exists(local, (alias,)):
            raise ItemError("Another local copy is linked to this file. Check both versions.")
        _done(db, alias)
        return
    try:
        with os.fdopen(local.open((alias,), os.O_RDONLY), "rb") as src:
            fcntl.flock(src, fcntl.LOCK_EX | fcntl.LOCK_NB)
            info = os.fstat(src.fileno())
            sig = signature(info)
            pin(db, alias, info)
            if time.time() - info.st_ctime < sync.SETTLE:
                exchange.waiting += 1
                return
            folder = folders._folder(drive.info(parent), parent)
            folders._can_add(folder)
            if folders.route(drive, folder) != route:
                raise ItemError("The destination moved. Your pending file was kept on this computer.")
            siblings = drive.browse(parent, folder.get("driveId"))
            with tempfile.TemporaryFile(dir=rt.STATE) as staged:
                shutil.copyfileobj(src, staged, 1024 * 1024)
                if (staged.tell() != info.st_size or signature(os.fstat(src.fileno())) != sig
                        or signature(local.stat((alias,))) != sig):
                    exchange.waiting += 1
                    return
                digest = checksum(staged)
                exchange.report("Uploading", "/".join(path))
                known = transfer(exchange, alias, folder, name, siblings, staged, info, digest,
                                 tagged=bool(tagged), virtual=True, ident=ident, sent=sent)
        # Reuse the normal journaled transition to a managed download.
        with changes.plan(cfg, db, local, known) as apply:
            apply(known)
        _done(db, alias)
        exchange.sent += 1
        exchange.report("Uploaded", "/".join(path))
    except BlockingIOError:
        exchange.waiting += 1


def _recover(path, exchange, alias):
    """Older editor heuristics stranded some visible files without a parent ID.

    A path can now belong to a different shared folder. Preserve the bytes
    outside every upload tree, even if the old folder no longer exists.
    """
    db, local, cfg = exchange.journal, exchange.backing, exchange.edits.cfg
    # A rename or new queue entry can intervene before we acquire the lock.
    if not db.db.execute("""SELECT 1 FROM scratch LEFT JOIN pending_uploads USING(alias)
            WHERE path=? AND alias=? AND parent IS NULL""", ("/" + "/".join(path), alias)).fetchone():
        return
    if not ALIAS.fullmatch(alias) or db.bound(alias) or db.reserved(alias) or not changes.connected(cfg):
        raise ItemError("Cannot confirm the source of this local file. Check both copies.")
    try:
        with os.fdopen(local.open((alias,), os.O_RDONLY), "rb") as src:
            fcntl.flock(src, fcntl.LOCK_EX | fcntl.LOCK_NB)
            info = os.fstat(src.fileno())
            pin(db, alias, info)
            if time.time() - info.st_ctime < sync.SETTLE:
                exchange.waiting += 1
                return
            with edits.storage(cfg, True, local) as cache:
                changes._parents(cache, ("Recovered",))
                dest = changes._unused(cache, ("Recovered",), path[-1])
                local.transfer((alias,), cache, dest, info)
    except BlockingIOError:
        exchange.waiting += 1
        return
    saved = browser.downloads(cfg).joinpath(*dest).relative_to(Path.home())
    db.db.execute("INSERT INTO activity VALUES('Recovered locally',?,?)",
                  (f"Not uploaded · ~/{saved}", time.time()))
    _done(db, alias)


def run(exchange):
    with exchange.journal.serialized():
        exchange.journal.db.execute("""DELETE FROM pending_uploads WHERE NOT EXISTS
                  (SELECT 1 FROM scratch WHERE scratch.alias=pending_uploads.alias)""")
    jobs = exchange.journal.db.execute("""SELECT path,alias,parent FROM scratch
               LEFT JOIN pending_uploads USING(alias)""").fetchall()
    for path, alias, parent in jobs:
        parts = Path(path.lstrip("/")).parts
        if parent is not None:
            exchange._attempt(_send, parts, exchange, alias)
        elif parts and sync.allowed(parts[-1]):
            exchange._attempt(_recover, parts, exchange, alias)
