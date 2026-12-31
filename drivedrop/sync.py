# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""File exchange and per-account history. Only linked files can update an existing ID."""
import fcntl
import hashlib
import os
import re
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
import time
from contextlib import contextmanager
from typing import NamedTuple

from . import marker
from .drive import DriveError, FOLDER, ItemError

SETTLE = 4
DIR_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
READ_FLAGS = os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK


class SyncError(RuntimeError):
    pass


class Reservation(NamedTuple):
    ident: str
    parent: str
    name: str
    stamp: str
    digest: str
    prior: str | None


def editor_temporary(name):
    """Names editors may keep locally until a final rename."""
    return name.startswith(".") or name.lower().endswith(("~", ".tmp", ".swp"))


def allowed(name):
    if not isinstance(name, str) or not name or "/" in name or editor_temporary(name):
        return False
    folded = name.casefold()
    if (folded.startswith(("client_secret", "google-desktop.", "drivedrop-production."))
            and (folded.endswith(".json") or ".json." in folded)):
        return False
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        return False
    try:
        if len(name.encode()) > 255:
            return False
    except UnicodeError:
        return False
    return not folded.endswith((".part", ".crdownload", ".download"))


def signature(info):
    return f"{info.st_dev}-{info.st_ino}-{info.st_size}-{info.st_mtime_ns}-{info.st_ctime_ns}"


def checksum(stream):
    # Drive's md5Checksum is a transfer integrity check, not a security credential.
    stream.seek(0)
    digest = hashlib.file_digest(stream, lambda: hashlib.md5(usedforsecurity=False))
    stream.seek(0)
    return digest.hexdigest()


def alternate(name, digest, number=1):
    base, ext = os.path.splitext(name)
    if len(ext.encode()) > 50:
        base, ext = name, ""
    tag = digest[:8] + (f"-{number}" if number > 1 else "")
    suffix = f" ({tag}){ext}"
    base = base.encode()[:255 - len(suffix.encode())].decode(errors="ignore")
    return base + suffix


@contextmanager
def directory(root_fd, parts):
    """Use directory descriptors throughout to reject symlinks, including parents."""
    current = os.dup(root_fd)
    try:
        for name in parts:
            if not allowed(name):
                raise SyncError("Drive returned a folder name that cannot be used safely.")
            try:
                os.mkdir(name, 0o700, dir_fd=current)
            except FileExistsError:
                pass
            child = os.open(name, DIR_FLAGS, dir_fd=current)
            os.close(current)
            current = child
        yield current
    finally:
        os.close(current)


def inspect_file(fd, name):
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None, None
    if not stat.S_ISREG(info.st_mode):
        return "blocked", None
    with os.fdopen(os.open(name, READ_FLAGS, dir_fd=fd), "rb") as src:
        if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
            return "blocked", None
        value = checksum(src)
        if signature(info) != signature(os.fstat(src.fileno())):
            return "busy", None
        return value, signature(info)


def place(fd, preferred, digest, write):
    """Write a file once in the target directory, publish it with no-clobber link()."""
    if not allowed(preferred):
        raise SyncError("Choose a regular file with a visible name.")
    for i in range(1000):
        name = preferred if i == 0 else alternate(preferred, digest, i)
        present, sig = inspect_file(fd, name)
        if present == digest:
            return name, False, sig
        if present is not None:
            continue
        temp = f".drivedrop-{os.urandom(12).hex()}.part"
        handle = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600, dir_fd=fd)
        try:
            with os.fdopen(handle, "w+b") as dst:
                write(dst)
                dst.flush()
                if checksum(dst) != digest:
                    raise SyncError(f"Could not verify {name}. Will retry.")
                os.fsync(dst.fileno())
            try:
                os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
            except FileExistsError:
                continue
        finally:
            os.unlink(temp, dir_fd=fd)
        # The link count changes ctime. Capture the final signature after unlink.
        current, sig = inspect_file(fd, name)
        return name, True, sig if current == digest else None
    raise SyncError(f"Too many name conflicts for {preferred}.")


def import_files(folder, paths):
    """Copy local files dropped onto the window. The folder itself accepts entire trees."""
    count = 0
    fd = os.open(folder, DIR_FLAGS)
    try:
        for path in paths:
            src = Path(path)
            if not allowed(src.name) or not stat.S_ISREG(src.lstat().st_mode):
                raise SyncError("Choose regular files. To share folders, copy them into DriveDrop in Files.")
            with os.fdopen(os.open(src, READ_FLAGS), "rb") as data:
                if not stat.S_ISREG(os.fstat(data.fileno()).st_mode):
                    raise SyncError("Only regular files can be added.")
                _, created, _ = place(fd, src.name, checksum(data),
                                   lambda dest: shutil.copyfileobj(data, dest, 1024 * 1024))
                count += created
        return count
    finally:
        os.close(fd)


class Journal:
    """The two independent histories prevent re-sending files after a deletion."""
    def __init__(self, path):
        self.path = Path(path)
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS local (
                path TEXT PRIMARY KEY, signature TEXT, digest TEXT);
            CREATE TABLE IF NOT EXISTS copies (
                id TEXT PRIMARY KEY, path TEXT NOT NULL, signature TEXT NOT NULL,
                revision TEXT NOT NULL, downloaded INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS copies_by_path ON copies(path);
            CREATE TABLE IF NOT EXISTS edits (
                id TEXT PRIMARY KEY, path TEXT NOT NULL, downloaded INTEGER NOT NULL,
                checked REAL NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0,
                verified REAL NOT NULL DEFAULT 0, UNIQUE(downloaded,path));
            CREATE TABLE IF NOT EXISTS locations (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, parent TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS activity (
                action TEXT NOT NULL, name TEXT NOT NULL, stamp REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS moving (
                id TEXT PRIMARY KEY, path TEXT NOT NULL, downloaded INTEGER NOT NULL,
                name TEXT NOT NULL, parent TEXT NOT NULL, trashed INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS overlays (
                path TEXT PRIMARY KEY, id TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS overlays_by_id ON overlays(id);
            CREATE TABLE IF NOT EXISTS folder_pins (
                id TEXT PRIMARY KEY, stamp TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS folder_moves (
                id TEXT PRIMARY KEY, source TEXT NOT NULL, target TEXT NOT NULL,
                kind TEXT NOT NULL, name TEXT NOT NULL, parent TEXT NOT NULL, stamp TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS pending_uploads (
                alias TEXT PRIMARY KEY, parent TEXT NOT NULL, name TEXT NOT NULL,
                tagged INTEGER NOT NULL, route TEXT NOT NULL, ident TEXT, digest TEXT);
            CREATE TABLE IF NOT EXISTS reservations (
                path TEXT PRIMARY KEY, ident TEXT NOT NULL UNIQUE, parent TEXT NOT NULL,
                name TEXT NOT NULL, stamp TEXT NOT NULL, digest TEXT NOT NULL, prior TEXT);
            CREATE TABLE IF NOT EXISTS new_folders (
                path TEXT PRIMARY KEY, ident TEXT NOT NULL, parent TEXT NOT NULL, stamp TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS scratch (
                path TEXT PRIMARY KEY, alias TEXT NOT NULL UNIQUE);
            CREATE TABLE IF NOT EXISTS scratch_pins (
                alias TEXT PRIMARY KEY, stamp TEXT NOT NULL);
            CREATE TRIGGER IF NOT EXISTS release_scratch_pin AFTER DELETE ON scratch
                BEGIN DELETE FROM scratch_pins WHERE alias=OLD.alias; END;
            CREATE TABLE IF NOT EXISTS received (
                id TEXT, digest TEXT, PRIMARY KEY(id, digest));
        """)

    @contextmanager
    def serialized(self, *, interactive=False):
        # The mount and background service use separate processes. Never let
        # the upload scan treat a halfway-completed rename as a new file.
        with self.path.with_suffix(".changes.lock").open("a") as lock:
            if interactive:
                deadline = time.monotonic() + 3
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(.05)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def position(self, ident):
        return self.db.execute("SELECT name,parent FROM locations WHERE id=?", (ident,)).fetchone()

    def locate(self, item, *, initial=False):
        parents = item.get("parents", [])
        if len(parents) == 1:
            action = "IGNORE" if initial else "REPLACE"
            self.db.execute(f"INSERT OR {action} INTO locations VALUES(?,?,?)",
                            (item["id"], item["name"], parents[0]))

    def overlay(self, parts):
        result = self.db.execute("SELECT id FROM overlays WHERE path=?", ("/".join(parts),)).fetchone()
        return result[0] if result else None

    def local(self, path):
        return self.db.execute("SELECT signature, digest FROM local WHERE path=?", (path,)).fetchone()

    def reserved(self, path):
        row = self.db.execute("""SELECT ident,parent,name,stamp,digest,prior
                                 FROM reservations WHERE path=?""", (path,)).fetchone()
        return Reservation(*row) if row else None

    def seen(self, item):
        return self.db.execute("SELECT 1 FROM received WHERE id=? AND digest=?",
                               (item["id"], item["md5Checksum"])).fetchone() is not None

    def remember_copy(self, file_id, path, sig, revision, downloaded):
        if self.db.execute("""SELECT 1 FROM edits WHERE id=? AND (path!=? OR downloaded!=?)""",
                           (file_id, path, int(downloaded))).fetchone():
            raise SyncError(f"{path} already syncs from another location. Edit the linked file in DriveDrop.")
        self.db.execute("INSERT OR REPLACE INTO copies VALUES(?,?,?,?,?)",
                        (file_id, path, sig, revision, int(downloaded)))

    def bind(self, ident):
        self.db.execute("""INSERT OR IGNORE INTO edits(id,path,downloaded)
                        SELECT id,path,downloaded FROM copies WHERE id=? AND revision LIKE 'md5:%'""",
                        (ident,))

    def linked(self, ident):
        return self.db.execute("""SELECT path,signature,revision,downloaded,generation FROM copies
                 JOIN edits USING(id,path,downloaded) WHERE id=?""", (ident,)).fetchone()

    def bound(self, path):
        return self.db.execute("SELECT id,generation FROM edits WHERE downloaded=0 AND path=?",
                               (path,)).fetchone()

    def detach(self, path):
        # A new file at a deliberately vacated path is not an edit to the old ID.
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("""DELETE FROM local WHERE path=? OR substr(path,1,length(?)+1)=?||'/'""",
                            (path, path, path))
            for table in ("edits", "copies"):
                self.db.execute(f"""DELETE FROM {table} WHERE downloaded=0 AND
                           (path=? OR substr(path,1,length(?)+1)=?||'/')""", (path, path, path))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def record(self, item, path, sig):
        digest = item["md5Checksum"]
        if "name" in item:
            self.locate(item, initial=True)
        self.db.execute("INSERT OR IGNORE INTO received VALUES(?,?)", (item["id"], digest))
        if sig is not None:
            self.remember_copy(item["id"], path, sig, "md5:" + digest, False)
            self.db.execute("INSERT OR REPLACE INTO local VALUES(?,?,?)", (path, sig, digest))

    def close(self):
        self.db.close()


def tree(root, items):
    """Map only marked descendants of the selected Drive folder. Merge duplicate folders."""
    children = {}
    for obj in sorted(items, key=lambda o: o["id"]):
        for parent in obj.get("parents", []):
            children.setdefault(parent, []).append(obj)
    dirs, files, visited = {(): root}, {}, {root}
    todo = [((), root)]
    blocked = 0
    while todo:
        path, parent = todo.pop()
        for obj in children.get(parent, []):
            if obj["id"] in visited:
                continue
            visited.add(obj["id"])
            if not allowed(obj["name"]) or len(path) > 128:
                blocked += 1
                continue
            key = (*path, obj["name"])
            if obj["mimeType"] == FOLDER:
                dirs.setdefault(key, obj["id"])
                todo.append((key, obj["id"]))
            elif (re.fullmatch(r"[0-9a-f]{32}", obj.get("md5Checksum") or "")
                  and not obj["mimeType"].startswith("application/vnd.google-apps.")):
                files.setdefault(key, []).append(obj)
            else:
                blocked += 1
    return dirs, files, blocked


class Exchange:
    def __init__(self, drive, folder, root_id, journal, report=lambda *args: None, on_demand=False, local_fd=None, edits=None):
        self.edits = edits
        self.local_fd = local_fd
        self.on_demand = on_demand
        self.drive, self.folder, self.root_id = drive, Path(folder), root_id
        self.journal, self.report = journal, report

    def run(self):
        if self.local_fd is None and (not self.folder.is_dir() or self.folder.is_symlink()
                                      or self.folder.is_mount()):
            raise SyncError("Restore your local DriveDrop folder to resume sharing.")
        from .runtime import my_drive
        self.direct = bool(self.edits and my_drive(self.edits.cfg))
        items = (self.drive.root_snapshot(self.root_id) if self.direct
                 else self.drive.snapshot(self.root_id))
        self.dirs, self.files, blocked = tree(self.root_id, items)
        self.ambiguous = set()
        if self.edits:
            paths = {ident: path for path, ident in self.dirs.items()}
            for folder in items:
                if folder["mimeType"] == FOLDER:
                    for parent in folder.get("parents", []):
                        if parent in paths:
                            path = (*paths[parent], folder["name"])
                            if self.dirs.get(path, folder["id"]) != folder["id"]:
                                self.ambiguous.add(path)
        self.confirmations_changed = False
        if self.edits:
            # Recover the most recently verified identity on a 1.3/1.4 upgrade.
            # Ambiguous old matches must never select an arbitrary Drive file.
            self.journal.db.execute("""INSERT OR IGNORE INTO edits(id,path,downloaded)
                SELECT c.id,c.path,0 FROM copies c JOIN local l ON l.path=c.path
                WHERE c.downloaded=0 AND l.signature=c.signature AND c.revision='md5:'||l.digest
                GROUP BY c.path HAVING count(*)=1""")
        if self.on_demand and not self.edits:
            # A previous upload may have been changed or removed on the web.
            # Keep upload history so deletion never causes automatic re-upload.
            revisions = {e["id"]: "md5:" + e["md5Checksum"]
                         for entries in self.files.values() for e in entries}
            stale = [(ident, revision) for ident, revision in self.journal.db.execute(
                "SELECT id,revision FROM copies WHERE downloaded=0")
                if revisions.get(ident) != revision]
            if stale:
                self.journal.db.executemany(
                    "DELETE FROM copies WHERE id=? AND revision=? AND downloaded=0", stale)
                self.confirmations_changed = True
        self.sent = self.got = self.waiting = 0
        self.errors = []
        if blocked:
            self.errors.append(f"Skipped {blocked} unsupported Drive item(s). Check names and file types.")
        # Only the unmounted directory is uploadable. Never scan the virtual Drive.
        root_fd = os.dup(self.local_fd) if self.local_fd is not None else os.open(self.folder, DIR_FLAGS)
        try:
            if self.edits:
                from .backing import Backing
                from . import folders, staging
                from .changes import recover
                self.backing = Backing(root_fd)
                with self.journal.serialized():
                    recover(self.edits.cfg, self.journal, self.backing)
                    folders.reconcile(self, items)
                staging.run(self)
            def fail(exc):
                self.errors.append(f"Could not read a folder. {exc.strerror}.")
            for base, dirs, files, fd in os.fwalk(".", dir_fd=root_fd, follow_symlinks=False, onerror=fail):
                parts = Path(base).parts
                dirs[:] = [d for d in dirs if allowed(d) and len(parts) < 128]
                if self.edits and parts:
                    if parts in self.conflicts:
                        dirs.clear()
                        continue
                    self._attempt(folders.scan, parts, self, fd)
                    if parts not in self.scanned:
                        dirs.clear()
                        continue
                for name in files:
                    if not parts and name == marker.NAME and (self.local_fd is None and marker.is_marker(self.folder)):
                        continue
                    if allowed(name):
                        self._attempt(self._send, (*parts, name), fd)
            if self.edits:
                self.edits.run(self, root_fd)
            for path, objects in (() if self.on_demand else self.files.items()):
                for obj in objects:
                    if not self.journal.seen(obj):
                        self._attempt(self._receive, path, obj, root_fd)
        finally:
            os.close(root_fd)
        if self.errors:
            extra = f" (+{len(self.errors) - 1} more)" if len(self.errors) > 1 else ""
            raise SyncError(self.errors[0] + extra)
        return self.sent, self.got, self.waiting

    def _attempt(self, method, path, *args):
        try:
            if self.edits:
                with self.journal.serialized():
                    if self.journal.db.execute("SELECT 1 FROM moving UNION ALL SELECT 1 FROM folder_moves LIMIT 1").fetchone():
                        raise SyncError("Finishing a previous file move. Will retry.")
                    method(path, *args)
            else:
                method(path, *args)
        except OSError as exc:
            self.errors.append(f"Could not access {'/'.join(path)}. {exc.strerror}.")
        except ItemError as exc:
            self.errors.append(f"{'/'.join(path)} — {exc}")
        except SyncError as exc:
            self.errors.append(str(exc))

    def _parent(self, parts):
        for n in range(1, len(parts) + 1):
            key = parts[:n]
            if key not in self.dirs:
                if key in self.files:
                    raise SyncError(f"A Drive file is in the way of the folder {'/'.join(key)}.")
                folder = self.drive.mkdir(self.dirs[key[:-1]], key[-1])
                self.dirs[key] = folder["id"]
        return self.dirs[parts]

    def _verified(self, candidate):
        # Recheck deduplication by ID under the same lock as the mount. A folder
        # snapshot taken before a trash or move must never reclaim a reused name.
        if not self.edits:
            return candidate
        current = self.drive.info(candidate["id"])
        if current.get("trashed") or any(current.get(k) != candidate.get(k)
                for k in ("id", "name", "parents", "md5Checksum", "mimeType")):
            raise SyncError("The destination changed during this check. Will retry.")
        return current

    def _send(self, path, fd):
        name, local = path[-1], "/".join(path)
        if self.edits and path[:-1]:
            parent = path[:-1]
            if (self.journal.overlay(parent) != self.dirs.get(parent)
                    or not os.path.samestat(self.backing.stat(parent), os.fstat(fd))):
                raise SyncError("This folder was moved. Will check again.")
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            return
        if self.edits and self.journal.bound(local):
            return  # Never fall back to creating a second ID, even after a failed update.
        if any(path[:len(dup)] == dup for dup in self.ambiguous):
            raise SyncError(f"More than one Google Drive folder matches the destination of {local}.")
        reserved = self.journal.reserved(local) if self.direct else None
        sig, previous = signature(info), None if reserved else self.journal.local(local)
        if self.edits and previous:
            # A pre-1.3 journal has no copies table entries. Only migrate one
            # unique, previously witnessed ID with the last confirmed digest.
            matches = [i for i in self.files.get(path, ()) if
                       i["md5Checksum"] == previous[1] and self.journal.seen(i)]
            if len(matches) > 1:
                raise SyncError(f"Several Drive files match {local}. Check their names in Google Drive.")
            if matches:
                match = self._verified(matches[0])
                self.journal.remember_copy(match["id"], local, previous[0], "md5:" + previous[1], False)
                self.journal.bind(match["id"])
                return
            if previous[0] == sig:
                return
        if previous and previous[0] == sig:
            # Backfill upload badges for pre-1.3 journals on the first successful check.
            for match in self.files.get(path, ()):
                if match["md5Checksum"] == previous[1]:
                    self.journal.db.execute("INSERT OR IGNORE INTO copies VALUES(?,?,?,?,0)",
                                            (match["id"], local, sig, "md5:" + previous[1]))
                    break
            return
        if time.time() - info.st_ctime < SETTLE:
            self.waiting += 1
            return
        # Stage a stable, anonymous copy so a concurrent write cannot alter an upload.
        with os.fdopen(os.open(name, READ_FLAGS, dir_fd=fd), "rb") as src, \
                tempfile.TemporaryFile(dir=self.folder if self.local_fd is None else f"/proc/self/fd/{self.local_fd}") as staged:
            if self.edits:
                # A slow copy or a staged editor save can be quiet for longer
                # than SETTLE. Wait until the mount drops its writer lock.
                try:
                    fcntl.flock(src, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self.waiting += 1
                    return
            if signature(os.fstat(src.fileno())) != sig:
                self.waiting += 1
                return
            shutil.copyfileobj(src, staged, 1024 * 1024)
            if signature(os.fstat(src.fileno())) != sig or staged.tell() != info.st_size:
                self.waiting += 1
                return
            digest = checksum(staged)
            if previous and previous[1] == digest:
                self.journal.db.execute("UPDATE local SET signature=? WHERE path=?", (sig, local))
                for match in self.files.get(path, ()):
                    if match["md5Checksum"] == digest:
                        self.journal.record(self._verified(match), local, sig)
                        break
                return
            parent = self._parent(path[:-1])
            for i in range(1000):
                if reserved:
                    # A lost response can leave our own draft in the listing.
                    # Never pick a new name or adopt a sibling on this retry.
                    target = reserved.name
                    key = (*path[:-1], target)
                    break
                target = name if i == 0 else alternate(name, digest, i)
                key = (*path[:-1], target)
                others = self.files.get(key, [])
                if self.edits and others:
                    if any((linked := self.journal.linked(item["id"])) and
                           (linked[0] != local or linked[3]) for item in others):
                        raise SyncError(f"{local} already syncs from another location. Edit the linked file in DriveDrop.")
                    if sum(item["md5Checksum"] == digest for item in others) > 1:
                        raise SyncError(f"Several Drive files match {local}. Check their names in Google Drive.")
                for entry in others:
                    if entry["md5Checksum"] == digest:
                        self.journal.record(self._verified(entry), local, sig)
                        if self.edits:
                            self.journal.bind(entry["id"])
                        return
                if not others and key not in self.dirs:
                    break
            else:
                raise SyncError(f"Too many name conflicts for {local}.")
            self.report("Uploading", local)
            if self.edits and (self.direct or path[:-1]):
                from .folders import confirm_parent
                checked = confirm_parent(self, path[:-1])
                if parent != checked["id"]:
                    raise SyncError("The destination folder changed. Will check again.")
                if self.direct:
                    from .staging import transfer
                    siblings = self.drive.named_children(checked, target)
                    item = transfer(self, local, checked, target, siblings, staged, info, digest,
                                    tagged=True)
                else:
                    item = self.drive.upload_to(checked, target, staged, info.st_size, tagged=True)
            else:
                item = self.drive.upload(parent, target, staged, info.st_size)
            if item.get("md5Checksum") != digest:
                raise DriveError(f"Drive could not confirm the contents of {local}.")
            self.files[key] = [item]
            if not self.direct:
                self.journal.record(item, local, sig)
                if self.edits:
                    self.journal.bind(item["id"])
            self.sent += 1
            self.report("Uploaded", "/".join(key))

    def _receive(self, path, item, root_fd):
        with directory(root_fd, path[:-1]) as fd:
            def write(stream):
                self.report("Downloading", "/".join(path))
                self.drive.download(item["id"], stream)
            name, created, sig = place(fd, path[-1], item["md5Checksum"], write)
            local = "/".join((*path[:-1], name))
            self.journal.record(item, local, sig)
            if created:
                self.got += 1
                self.report("Downloaded", local)
