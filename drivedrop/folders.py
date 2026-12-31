# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""One Drive operation per folder; physical upload directories are pinned to IDs."""
from contextlib import closing, contextmanager
import errno
import fcntl
import json
import os
from pathlib import Path
import stat
import time

from . import browser, changes, edits, runtime as rt
from .drive import FOLDER, ItemError
from .sync import Journal, SyncError, allowed, signature

_BUSY = "Finish syncing the files in this folder before moving it or sending it to Trash."
_CHANGED = "The folder changed. Refresh Files before trying again."
_RESERVED = {"root", "shared", "drives"}


def _require(ok, code=errno.EROFS):
    if not ok:
        raise OSError(code, os.strerror(code))


def _stamp(info):
    if not stat.S_ISDIR(info.st_mode):
        raise ItemError(_CHANGED)
    return f"{info.st_dev}-{info.st_ino}"


def _path(parts):
    return "/".join(parts)


def _visible(parts):
    return bool(parts) and len(parts) <= 128 and all(allowed(p) for p in parts)


def _safe_name(name):
    return allowed(name) and browser.local_name(dict(name=name, mimeType=FOLDER)) == name


def _prefix(prefix, path):
    return path == prefix or path.startswith(prefix + "/")


def _folder(item, ident):
    if item.get("id") != ident or item.get("mimeType") != FOLDER or item.get("trashed"):
        raise ItemError(_CHANGED)
    return item


def _mapped(db, ident):
    rows = db.db.execute("SELECT path FROM overlays WHERE id=?", (ident,)).fetchall()
    if len(rows) > 1:
        raise ItemError("More than one local folder is linked to this Drive folder.")
    return Path(rows[0][0]).parts if rows else None


def _pin(db, ident, info):
    stamp = _stamp(info)
    stored = db.db.execute("SELECT stamp FROM folder_pins WHERE id=?", (ident,)).fetchone()
    if stored and stored[0] != stamp:
        raise ItemError("A different local folder now has this name. Check its contents before syncing.")
    db.db.execute("INSERT OR IGNORE INTO folder_pins VALUES(?,?)", (ident, stamp))
    return stamp


def _bind(db, parts, info, item):
    ident = item["id"]
    if db.overlay(parts) not in (None, ident) or _mapped(db, ident) not in (None, parts):
        raise ItemError(_CHANGED)
    _pin(db, ident, info)
    db.db.execute("INSERT OR IGNORE INTO overlays VALUES(?,?)", (_path(parts), ident))
    db.locate(item, initial=True)
    db.db.execute("DELETE FROM new_folders WHERE path=?", (_path(parts),))


def _can_add(item):
    _require(item.get("capabilities", {}).get("canAddChildren") is True, errno.EROFS)


def _tagged(cfg, parent):
    return (parent["id"] == cfg["root_id"] or
            parent.get("appProperties", {}).get("drivedrop") in ("item", "root"))


def _free(drive, parent, name, ignore=None):
    for child in drive.browse(parent["id"], parent.get("driveId")):
        if not child.get("trashed") and child["id"] != ignore and browser.local_name(child) == name:
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST))


def _make_local(drive, cfg, db, backing, parts, parent, info):
    """Retry a create after a lost reply using the same preallocated ID."""
    name = parts[-1]
    _require(_safe_name(name), errno.EINVAL)
    saved = db.db.execute("SELECT ident,parent,stamp FROM new_folders WHERE path=?",
                          (_path(parts),)).fetchone()
    if saved and saved[1:] != (parent["id"], _stamp(info)):
        raise ItemError(_CHANGED)
    _can_add(parent)
    _free(drive, parent, name, saved[0] if saved else None)
    ident = saved[0] if saved else drive.new_id()
    if not saved:
        db.db.execute("INSERT INTO new_folders VALUES(?,?,?,?)",
                      (_path(parts), ident, parent["id"], _stamp(info)))
    if not changes.connected(cfg):
        raise ItemError(_CHANGED)
    current = next((i for i in drive.browse(parent["id"]) if i["id"] == ident), None) if saved else None
    if not current:
        current = drive.create_folder(parent, name, tagged=True, ident=ident)
    _folder(current, ident)
    if (changes.position(current) != (name, parent["id"])
            or not os.path.samestat(info, backing.stat(parts))):
        raise ItemError(_CHANGED)
    _bind(db, parts, info, current)
    return current


def parent_for(fs, db, parts):
    """Resolve writable directories, without following shortcuts or synthetic roots."""
    drive = fs.client.session()
    _require(changes.connected(fs.cfg), errno.ESTALE)
    if not parts or fs._local(parts):
        _require(not parts or _visible(parts), errno.EINVAL)
        ident = fs.cfg["root_id"]
        parent = _folder(drive.info(ident), ident)
        for n in range(1, len(parts) + 1):
            key = parts[:n]
            info = fs.local.stat(key)
            link = db.overlay(key)
            if not link:
                parent = _make_local(drive, fs.cfg, db, fs.local, key, parent, info)
            else:
                fs._identity(key, link)
                current = _folder(drive.info(link), link)
                _require(changes.position(current) == (key[-1], parent["id"]), errno.ESTALE)
                _pin(db, link, info)
                parent = current
    else:
        entry = fs._remote(parts)
        expected = entry.item
        ident = expected["id"]
        _require(expected["mimeType"] == FOLDER and ident not in _RESERVED)
        fs._identity(parts, ident)
        parent = _folder(drive.info(ident), ident)
        _require(changes.position(parent) == changes.position(expected), errno.ESTALE)
    _can_add(parent)
    return parent


def create(fs, parts, mode):
    """Create an empty cloud folder immediately, even if it never receives a file."""
    _require(_safe_name(parts[-1]), errno.EINVAL)
    with fs.network, closing(Journal(rt.journal_path(fs.cfg))) as db, db.serialized(interactive=True):
        _require(not fs._local(parts) and parts[-1] not in fs._children(parts[:-1]), errno.EEXIST)
        parent = parent_for(fs, db, parts[:-1])
        drive = fs.client.session()
        name = parts[-1]
        if fs._local(parts[:-1]):
            _free(drive, parent, name)
            fs.local.mkdir(parts, mode | 0o700)
            try:
                item = _make_local(drive, fs.cfg, db, fs.local, parts, parent, fs.local.stat(parts))
            except BaseException:
                # Keep a pending create only if the request could have reached
                # Drive. An ambiguous reply is resolved by ID on the next pass.
                if not db.db.execute("SELECT 1 FROM new_folders WHERE path=?", (_path(parts),)).fetchone():
                    fs.local.rmdir(parts)
                rt.wake()
                raise
        else:
            _free(drive, parent, name)
            item = drive.create_folder(parent, name, tagged=_tagged(fs.cfg, parent))
            _folder(item, item["id"])
            _require(changes.position(item) == (name, parent["id"]), errno.EIO)
            db.locate(item)
        fs.presented.get(parts[:-1], {}).pop(name, None)
        fs._remember(parts, item["id"])
        fs.dirs.clear()
        db.db.execute("INSERT INTO activity VALUES('Created',?,?)", (name, time.time()))
        changes.signal()
    fs._changed(parts)
    return 0


def _inside(drive, ancestor, parent, cfg):
    """Check ID ancestry, including aliases and paths beyond the app folder."""
    seen = set()
    while parent:
        if parent == ancestor:
            return True
        if parent == "root":
            return False
        if parent in seen or len(seen) > 256:
            raise ItemError(_CHANGED)
        seen.add(parent)
        item = drive.info(parent)
        if item["id"] != parent or item["mimeType"] != FOLDER:
            raise ItemError(_CHANGED)
        parents = item.get("parents", [])
        if len(parents) > 1:
            raise ItemError(_CHANGED)
        parent = parents[0] if parents else None
    return False


def route(drive, folder):
    """Snapshot the destination chain so queued data cannot follow a web move."""
    chain, seen = [], set()
    while True:
        ident = folder["id"]
        if ident in seen or len(seen) > 128:
            raise ItemError(_CHANGED)
        seen.add(ident)
        _folder(folder, ident)
        parents = folder.get("parents", [])
        chain.append((ident, folder["name"], folder.get("driveId"), parents))
        if not parents or parents == ["root"]:
            return json.dumps(chain, separators=(",", ":"))
        if len(parents) != 1:
            raise ItemError(_CHANGED)
        folder = _folder(drive.info(parents[0]), parents[0])


def confirm_parent(exchange, parts):
    parent = exchange.root_id
    if not parts:
        current = _folder(exchange.drive.info(parent), parent)
        _can_add(current)
        return current
    for n in range(1, len(parts) + 1):
        key = parts[:n]
        ident = exchange.journal.overlay(key)
        if not ident:
            raise ItemError(_CHANGED)
        current = _folder(exchange.drive.info(ident), ident)
        if changes.position(current) != (key[-1], parent):
            raise ItemError(_CHANGED)
        _pin(exchange.journal, ident, exchange.backing.stat(key))
        parent = ident
    _can_add(current)
    return current


def _clean_tree(db, files, before):
    """Never move a partly uploaded local tree out of the upload scan."""
    pending = [before]
    while pending:
        parts = pending.pop()
        ident = db.overlay(parts)
        if not ident:
            raise ItemError(_BUSY)
        _pin(db, ident, files.stat(parts))
        for name in files.names(parts):
            if not allowed(name):
                continue
            key = (*parts, name)
            info = files.stat(key)
            if stat.S_ISDIR(info.st_mode):
                pending.append(key)
                continue
            bound = db.bound(_path(key))
            row = db.linked(bound[0]) if bound else None
            if not row or row[1] != signature(info) or info.st_nlink != 1:
                raise ItemError(_BUSY)
            with os.fdopen(files.open(key, os.O_RDONLY), "rb") as src:
                fcntl.flock(src, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if signature(os.fstat(src.fileno())) != row[1]:
                    raise ItemError(_BUSY)


def _guard_children(fs, db, src, ident):
    """Check open writers, queued uploads and edited downloads, including other views."""
    drive = fs.client.session()
    for handle in list(fs.handles.values()):
        if handle.writable:
            if handle.parts[:len(src)] == src:
                raise ItemError(_BUSY)
            if handle.remote:
                loc = changes.position(handle.remote.item)
                if loc and _inside(drive, ident, loc[1], fs.cfg):
                    raise ItemError(_BUSY)
    for (parent,) in db.db.execute("SELECT DISTINCT parent FROM pending_uploads"):
        if _inside(drive, ident, parent, fs.cfg):
            raise ItemError(_BUSY)
    # Older mounts left visible scratch files without a destination ID.
    # Keep their original paths reachable until local recovery completes.
    prefix = "/" + _path(src) + "/"
    for (path,) in db.db.execute("""SELECT path FROM scratch LEFT JOIN pending_uploads USING(alias)
            WHERE parent IS NULL AND substr(path,1,length(?))=?""", (prefix, prefix)):
        if allowed(Path(path).name):
            raise ItemError(_BUSY)
    for path, sig, parent in db.db.execute("""SELECT path,signature,parent FROM copies
            JOIN edits USING(id,path,downloaded) JOIN locations USING(id) WHERE downloaded=1"""):
        with edits.storage(fs.cfg, True, fs.local) as cache:
            try:
                info = cache.stat(Path(path).parts)
            except FileNotFoundError:
                continue
        if signature(info) != sig and _inside(drive, ident, parent, fs.cfg):
            raise ItemError(_BUSY)


def _rewrite(db, ident, old, new, kind, name, parent, stamp):
    """Rebase every descendant path in one transaction, without changing file IDs."""
    conn = db.db
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Prefix comparisons use substr, so %, _ and unicode are literal names.
        below = "(path=? OR substr(path,1,length(?)+1)=?||'/')"
        match = (old, old, old)
        if kind == "local":
            for table in ("overlays", "local", "edits", "copies"):
                only = "downloaded=0 AND " if table in ("edits", "copies") else ""
                conn.execute(f"UPDATE {table} SET path=?||substr(path,length(?)+1) WHERE {only}{below}",
                             (new, old, *match))
        else:
            conn.execute(f"DELETE FROM folder_pins WHERE id IN (SELECT id FROM overlays WHERE {below})", match)
            if kind == "trash":
                conn.execute(f"DELETE FROM locations WHERE id IN (SELECT id FROM overlays WHERE {below})", match)
                conn.execute(f"DELETE FROM locations WHERE id IN (SELECT id FROM copies WHERE downloaded=0 AND {below})", match)
            for table in ("overlays", "local"):
                conn.execute(f"DELETE FROM {table} WHERE {below}", match)
            for table in ("edits", "copies"):
                if kind == "trash":
                    conn.execute(f"DELETE FROM {table} WHERE downloaded=0 AND {below}", match)
                else:
                    conn.execute(f"""UPDATE {table} SET path=?||substr(path,length(?)+1), downloaded=1
                                     WHERE downloaded=0 AND {below}""", (new, old, *match))
        if kind != "trash":
            conn.execute("INSERT OR REPLACE INTO locations VALUES(?,?,?)", (ident, name, parent))
        conn.execute("DELETE FROM folder_moves WHERE id=?", (ident,))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    changes.signal()


def recover(cfg, db, local):
    for record in db.db.execute("SELECT * FROM folder_moves").fetchall():
        ident, old, new, kind, name, parent, stamp = record
        before, after = Path(old).parts, Path(new).parts
        with edits.storage(cfg, kind != "local", local) as dst:
            if changes._exists(local, before):
                if _stamp(local.stat(before)) != stamp:
                    raise SyncError("The original directory changed during an interrupted folder move.")
                db.db.execute("DELETE FROM folder_moves WHERE id=?", (ident,))
            elif changes._exists(dst, after) and _stamp(dst.stat(after)) == stamp:
                _rewrite(db, *record)
            else:
                raise SyncError("Check the location of " + old + " before syncing resumes.")


@contextmanager
def _plan(cfg, db, local, item, trash):
    ident = item["id"]
    before = _mapped(db, ident)
    if before is None:
        def online_only(result):
            if trash:
                db.db.execute("DELETE FROM locations WHERE id=?", (ident,))
            else:
                db.locate(result)
            changes.signal()
        yield online_only
        return
    info = local.stat(before)
    stamp = _pin(db, ident, info)
    _clean_tree(db, local, before)
    name, parent = changes.position(item) or (item["name"], "")
    base = () if parent == cfg["root_id"] else _mapped(db, parent)
    kind = "trash" if trash else ("cache" if base is None else "local")
    with edits.storage(cfg, kind != "local", local) as dst:
        if kind == "local":
            _require(_safe_name(name), errno.EINVAL)
            after = (*base, name)
            _require(after[:len(before)] != before, errno.EINVAL)
            _require(not changes._exists(dst, after) and not db.overlay(after), errno.EEXIST)
            if base:
                _pin(db, parent, dst.stat(base))
        else:
            prefix = ("Removed" if trash else "Folders",)
            changes._parents(dst, prefix)
            after = changes._unused(dst, prefix, before[-1] if trash else browser.local_name(item))
        _require(os.fstat(dst.root_fd).st_dev == info.st_dev, errno.EOPNOTSUPP)
        record = (ident, _path(before), _path(after), kind, name, parent, stamp)

        def apply(result):
            if not changes.connected(cfg):
                raise ItemError(_CHANGED)
            _clean_tree(db, local, before)
            db.db.execute("INSERT INTO folder_moves VALUES(?,?,?,?,?,?,?)", record)
            local.move_tree(before, dst, after, info)
            _rewrite(db, *record)
        yield apply


def change(fs, db, src, dest, *, rmdir=False):
    """Return None for files, False for local-only folders and True after a Drive change."""
    local = fs._local(src)
    if local and not stat.S_ISDIR(local.st_mode):
        _require(not rmdir, errno.ENOTDIR)
        return None
    if not rt.can_edit(fs.cfg):
        return False if local else None
    original = None
    if local:
        ident = db.overlay(src)
        if not ident:
            path = _path(src)
            # A legacy upload must be linked by the worker before exposing
            # any destructive action on its cloud counterpart.
            _require(not db.db.execute("""SELECT 1 FROM new_folders WHERE path=? UNION ALL
                SELECT 1 FROM overlays WHERE substr(path,1,length(?)+1)=?||'/' UNION ALL
                SELECT 1 FROM copies WHERE downloaded=0 AND substr(path,1,length(?)+1)=?||'/'
                LIMIT 1""", (path, path, path, path, path)).fetchone(), errno.EBUSY)
            return False
        _pin(db, ident, local)
    else:
        original = fs._remote(src).item
        if original["mimeType"] != FOLDER:
            _require(not rmdir, errno.ENOTDIR)
            return None
        ident = original["id"]
    _require(rmdir or dest is not None, errno.EISDIR)
    _require(ident not in _RESERVED and ident != fs.cfg["root_id"])
    _require(not db.db.execute("SELECT 1 FROM moving UNION ALL SELECT 1 FROM folder_moves LIMIT 1").fetchone(),
             errno.EBUSY)
    fs._identity(src, ident)
    _require(changes.connected(fs.cfg), errno.ESTALE)
    drive = fs.client.session()
    item = _folder(drive.info(ident), ident)
    legacy = item.get("appProperties", {}).get("drivedrop") == "root"
    _require((not legacy or rt.my_drive(fs.cfg)) and changes.position(item))
    if original:
        _require(changes.position(original) == changes.position(item)
                 and original.get("version") == item.get("version"), errno.ESTALE)
    if local:
        expected = db.overlay(src[:-1]) if len(src) > 1 else fs.cfg["root_id"]
        _require(changes.position(item) == (src[-1], expected), errno.ESTALE)
    if _mapped(db, ident):
        _require(db.position(ident) in (None, changes.position(item)), errno.ESTALE)
    caps = item.get("capabilities", {})
    trash = rmdir or changes.desktop_trash(dest)
    if trash:
        _require(caps.get("canTrash") is True)
        # The app root can itself have been moved on the Drive website.
        # Refuse to indirectly trash it by removing any ancestor.
        _require(not _inside(drive, ident, fs.cfg["root_id"], fs.cfg))
        if rmdir:
            _require(not drive.browse(ident, item.get("driveId"))
                     and (not local or not fs.local.names(src)), errno.ENOTEMPTY)
        name, parent = item["name"], None
    else:
        _require(dest[:len(src)] != src and _safe_name(dest[-1]), errno.EINVAL)
        _require(not fs._local(dest) and dest[-1] not in fs._children(dest[:-1]), errno.EEXIST)
        name = dest[-1]
        parent = None
        if name != item["name"]:
            _require(caps.get("canRename") is True)
        if dest[:-1] == src[:-1]:
            other = drive.info(item["parents"][0])
        else:
            _require(caps.get("canMoveItemWithinDrive") is True)
            if not dest[:-1] and not local:
                other = drive.info(drive.root_id())
                _can_add(other)
            else:
                other = parent_for(fs, db, dest[:-1])
            _require(item.get("driveId") == other.get("driveId"), errno.EPERM)
            parent = other["id"]
            _require(not _inside(drive, ident, parent, fs.cfg), errno.EINVAL)
        _free(drive, other, name, ident)
        _require(name != item["name"] or (parent and parent != item["parents"][0]), errno.EEXIST)

    _guard_children(fs, db, src, ident)
    wanted = dict(item, name=name)
    if parent:
        wanted["parents"] = [parent]
    with _plan(fs.cfg, db, fs.local, wanted, trash) as apply:
        _require(changes.connected(fs.cfg), errno.ESTALE)
        options = {"allow_legacy_folder": True} if legacy else {}
        result = (drive.trash_folder(item, **options) if trash else
                  drive.relocate_folder(item, name, parent, **options))
        _require(result.get("id") == ident and result.get("mimeType") == FOLDER
                 and bool(result.get("trashed")) == trash
                 and (trash or changes.position(result) == changes.position(wanted)), errno.EIO)
        apply(result)
    db.db.execute("INSERT INTO activity VALUES(?,?,?)",
                  ("Trashed" if trash else ("Moved" if parent else "Renamed"), name, time.time()))
    return True


def reconcile(exchange, items):
    """Apply incoming ancestor changes before the scanner sees any children."""
    db, local, cfg = exchange.journal, exchange.backing, exchange.edits.cfg
    exchange.scanned = set()
    exchange.conflicts = set()
    recover(cfg, db, local)
    by_id = {item["id"]: item for item in items if item["mimeType"] == FOLDER}
    exchange.folder_items = by_id
    rows = db.db.execute("SELECT path,id FROM overlays ORDER BY length(path)").fetchall()
    for path, ident in rows:
        parts = Path(path).parts
        if any(parts[:len(root)] == root for root in exchange.conflicts):
            continue
        try:
            _follow(exchange, db, cfg, local, parts, path, ident)
        except (ItemError, OSError, SyncError) as exc:
            if db.db.execute("SELECT 1 FROM folder_moves LIMIT 1").fetchone():
                raise
            exchange.conflicts.add(parts)
            exchange.errors.append(f"{path} — {exc}")


def _follow(exchange, db, cfg, local, parts, path, ident):
    if db.overlay(parts) != ident:
        return  # The ancestor was already moved in this pass.
    if not changes._exists(local, parts):
        # No remote inference from an absent directory. Drop the local
        # mapping so a new directory at this path cannot target the old ID.
        db.db.execute("DELETE FROM overlays WHERE path=?", (path,))
        db.db.execute("DELETE FROM folder_pins WHERE id=?", (ident,))
        return
    _pin(db, ident, local.stat(parts))
    old_parent = db.overlay(parts[:-1]) if len(parts) > 1 else cfg["root_id"]
    old = (parts[-1], old_parent)
    item = exchange.folder_items.get(ident)
    if not item or item.get("trashed") or changes.position(item) != old:
        item = exchange.drive.info(ident)
    if item.get("id") != ident or item.get("mimeType") != FOLDER:
        raise ItemError(_CHANGED)
    exchange.folder_items[ident] = item
    if not item.get("trashed") and changes.position(item) == old:
        db.locate(item)
        return
    if not changes.connected(cfg) or not changes.position(item) and not item.get("trashed"):
        raise ItemError(_CHANGED)
    # Older overlay records alone are insufficient proof of a moved tree.
    if db.position(ident) != old:
        raise ItemError("Check the old DriveDrop folder link for " + path + ".")
    trash = item.get("trashed") is True
    with _plan(cfg, db, local, item, trash) as apply:
        apply(item)
    exchange.report("Trashed" if trash else "Moved", path if trash else item["name"])
    exchange.confirmations_changed = True


def scan(parts, exchange, fd):
    """Sync empty folders too. Never adopt a same-name folder without evidence."""
    db, cfg, local = exchange.journal, exchange.edits.cfg, exchange.backing
    info = local.stat(parts)
    if not os.path.samestat(info, os.fstat(fd)):
        raise ItemError(_CHANGED)
    parent_id = db.overlay(parts[:-1]) if len(parts) > 1 else cfg["root_id"]
    if not parent_id or parts in exchange.ambiguous:
        raise ItemError("Cannot determine the destination folder.")
    ident = db.overlay(parts)
    if ident:
        _pin(db, ident, info)
        if db.position(ident) != (parts[-1], parent_id):
            raise ItemError(_CHANGED)
    else:
        # Migrate a previously uploaded tree only with a recorded child ID.
        old_id = exchange.dirs.get(parts)
        prior = db.db.execute("""SELECT id FROM copies WHERE downloaded=0 AND
                 substr(path,1,length(?)+1)=?||'/'""", (_path(parts), _path(parts))).fetchall()
        if prior:
            known = {i["id"] for key, entries in exchange.files.items()
                     if key[:len(parts)] == parts for i in entries}
            if not old_id or not all(r[0] in known for r in prior):
                raise ItemError("Check the linked files before syncing this directory.")
            item = _folder(exchange.drive.info(old_id), old_id)
            if changes.position(item) != (parts[-1], parent_id):
                raise ItemError(_CHANGED)
            _bind(db, parts, info, item)
            ident = old_id
        else:
            parent = _folder(exchange.drive.info(parent_id), parent_id)
            item = _make_local(exchange.drive, cfg, db, local, parts, parent, info)
            ident = item["id"]
            exchange.report("Created", _path(parts))
            changes.signal()
        exchange.folder_items[ident] = item
    exchange.dirs[parts] = ident
    exchange.scanned.add(parts)
