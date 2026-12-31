# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Account setup, per-user service controls and the background worker."""
from contextlib import closing, nullcontext
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import tempfile
import time
import uuid

from . import auth, cloud, helper, marker, native, personal, profile
from .drive import Drive, DriveError
from .sync import Exchange, Journal, SyncError

REHEARSAL = profile.rehearsal
_NAME = "drivedrop-rehearsal" if REHEARSAL else "drivedrop"
FOLDER = Path.home() / ("DriveDrop Demo" if REHEARSAL else "DriveDrop")
_state_home = Path(os.getenv("XDG_STATE_HOME") or "")
if not _state_home.is_absolute():
    _state_home = Path.home() / ".local/state"
STATE = _state_home / _NAME
CONFIG = STATE / "account.json"
STATUS = STATE / "status.json"
WAKE = STATE / "check-now"
UNIT = _NAME + ".service"


class SetupError(RuntimeError):
    pass


def message(exc):
    if isinstance(exc, (auth.AuthError, DriveError, SyncError, SetupError, helper.HelperError)):
        return str(exc)
    if isinstance(exc, OSError) and exc.strerror:
        return f"Could not access a local file. {exc.strerror}."
    if isinstance(exc, sqlite3.Error):
        return "Could not open the transfer history. Check free space and permissions."
    return f"DriveDrop encountered a problem ({type(exc).__name__}). Try again."


def read(path):
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
        return content if isinstance(content, dict) else {}
    except FileNotFoundError:
        return {}
    except ValueError:
        raise SetupError("DriveDrop could not read its settings. Check the local state directory.") from None


def write(path, content):
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=STATE, delete=False) as file:
        try:
            json.dump(content, file)
            file.flush()
            os.fsync(file.fileno())
            os.replace(file.name, path)
        finally:
            Path(file.name).unlink(missing_ok=True)


def systemctl(*args, check=True):
    command = ["/usr/bin/systemctl", "--user", *args, UNIT]
    if REHEARSAL:
        # Do not install or enable a persistent user unit for the demo account.
        if args == ("enable", "--now"):
            if systemctl("is-active", check=False):
                return True
            command = [
                "/usr/bin/systemd-run", "--user", "--quiet", "--collect", "--unit=" + UNIT,
                "--property=UMask=0077", "--property=PartOf=graphical-session.target",
                "--property=LimitCORE=0", "--property=StandardOutput=null",
                "--property=StandardError=null", "--property=TimeoutStopSec=20",
                "--setenv=XDG_STATE_HOME=" + str(STATE.parent),
                "/usr/bin/python3", "-B", "-Es", str(Path(__file__).resolve().parents[1]),
                "--rehearsal", "--background",
            ]
        elif args == ("disable", "--now"):
            command = ["/usr/bin/systemctl", "--user", "stop", UNIT]
        elif args not in (("restart",), ("is-active",)):
            raise SetupError("Unknown demo service request.")
    try:
        result = subprocess.run(
            command, capture_output=True, timeout=25,
            check=False, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise SetupError("Cannot reach your desktop session. Sign in to your Linux desktop and try again.") from None
    if REHEARSAL and args == ("disable", "--now") and result.returncode == 5:
        return True  # the transient service has already been collected
    if check and result.returncode:
        raise SetupError(f"Could not control DriveDrop. Run “systemctl --user status {UNIT}” for details.")
    return result.returncode == 0


def wake():
    WAKE.touch(mode=0o600)


def pause():
    cfg = read(CONFIG)
    if cfg:
        systemctl("disable", "--now")
        write(CONFIG, {**cfg, "paused": True})


def start():
    cfg = read(CONFIG)
    if not cfg:
        raise SetupError("Connect a Google account first.")
    write(CONFIG, {**cfg, "paused": False})
    try:
        systemctl("enable", "--now")
        wake()
    except Exception:
        write(CONFIG, {**cfg, "paused": True})
        raise


def disconnect():
    pause()
    cfg = read(CONFIG)
    if cfg:
        auth.forget(cfg["key"])
    marker.remove(FOLDER)
    for path in (CONFIG, STATUS, WAKE):
        path.unlink(missing_ok=True)


PUBLISHER_CLIENT = Path("/etc/drivedrop/google-desktop.json")
_config_home = Path(os.getenv("XDG_CONFIG_HOME") or "")
if not _config_home.is_absolute():
    _config_home = Path.home() / ".config"
PRIVATE_CLIENT = _config_home / _NAME / "google-desktop.json"
REQUIRE_PUBLISHER = Path(__file__).resolve().parents[1] / "REQUIRE_PUBLISHER"
BUNDLED_CLIENT = REQUIRE_PUBLISHER.with_name("desktop-client")


def packaged():
    # A damaged installation must not fall back to private setup or another provider.
    if BUNDLED_CLIENT.exists() or BUNDLED_CLIENT.is_symlink():
        return True
    try:
        return REQUIRE_PUBLISHER.read_bytes().strip() == b"desktop-client"
    except FileNotFoundError:
        return False
    except OSError:
        return True


def publisher_for(cfg):
    """Keep saved grants on the same client. Prefer package data on first use."""
    if cfg:
        client = cfg.get("client_id")
        if client in (auth.CLIENT_ID, cloud.CLIENT) or not can_browse(cfg):
            return None
        if not personal.publisher_id(client):
            return PUBLISHER_CLIENT
        if packaged():
            # Never send an existing account to a different browser client.
            # A previous private registration can outlive a change in app ID.
            try:
                if personal.bundled_client(BUNDLED_CLIENT)["client_id"] != client and PRIVATE_CLIENT.is_file():
                    return PRIVATE_CLIENT
            except auth.AuthError:
                pass
            return BUNDLED_CLIENT
        return PRIVATE_CLIENT
    if packaged():
        return BUNDLED_CLIENT
    if REQUIRE_PUBLISHER.is_file() or PRIVATE_CLIENT.exists() or PRIVATE_CLIENT.is_symlink():
        return PRIVATE_CLIENT
    return PUBLISHER_CLIENT if PUBLISHER_CLIENT.is_file() else None


def sign_in(cancel, method="rclone", path=None, progress=lambda message: None, browse=False):
    saved = read(CONFIG)
    if not saved and (REQUIRE_PUBLISHER.is_file() or packaged()) and (
            method != "desktop" or path != publisher_for(saved) or browse is not True):
        raise SetupError("Select Connect Google Drive to sign in with DriveDrop.")
    if method == "cloud":
        credentials = cloud.authorize(cancel, progress)
    elif method == "rclone":
        credentials = auth.authorize(cancel)
    elif method == "desktop":
        if not path or path.resolve().is_relative_to(FOLDER.resolve()):
            raise SetupError("Keep the Google setup file outside DriveDrop.")
        if path in (PRIVATE_CLIENT, BUNDLED_CLIENT) or browse:
            if browse is not True or path != publisher_for(saved):
                raise SetupError("Use the original Google sign-in method for this connection.")
            credentials = personal.authorize(path, cancel, browse=True, private=path == PRIVATE_CLIENT,
                                             bundled=path == BUNDLED_CLIENT, expected_client=saved.get("client_id"))
        else:
            credentials = personal.authorize(path, cancel)
    else:
        raise SetupError("Choose a sign-in method.")
    if cancel.is_set():
        raise SetupError("Sign-in canceled.")
    if saved and credentials["client_id"] != saved["client_id"]:
        raise SetupError("Use the original sign-in method to keep sharing the same folder.")
    with closing(Drive(credentials["access_token"], lambda: auth.refresh(credentials))) as drive:
        user_id, email = drive.account()
    if cancel.is_set():
        raise SetupError("Sign-in canceled.")
    if saved and user_id != saved["user_id"]:
        raise SetupError("Choose the same Google account as before, or disconnect this computer first.")
    return credentials, user_id, email


def needs_consent():
    """Ask before adopting an existing folder, especially after a change of account."""
    try:
        return not read(CONFIG) and FOLDER.is_dir() and not FOLDER.is_symlink() and any(
            path.name != marker.NAME or not marker.is_marker(FOLDER) for path in FOLDER.iterdir())
    except OSError:
        return True


def _check_demo_account(cfg):
    """Keep a populated rehearsal folder with the account that last used it."""
    expected = journal_path(cfg)
    owner = STATE / "demo-folder.json"
    if owner.is_symlink() or expected.is_symlink():
        raise SetupError("Use the original local demo settings to reconnect.")
    if not needs_consent():
        return
    if owner.exists():
        matches = read(owner).get("journal") == expected.name
    else:
        # Older demos kept only a journal named for the user, client and Drive
        # root. One matching journal is enough to resume after a disconnect.
        journals = list(STATE.glob("*.db"))
        matches = not journals or (journals == [expected] and expected.is_file())
    if not matches:
        raise SetupError("Choose the Google account you previously used with DriveDrop Demo. "
                         "Your files have stayed on this computer.")


def connect(credentials, user_id, email):
    """Called after sign-in and any necessary confirmation for an existing folder."""
    prior = read(CONFIG)
    if prior and (prior["user_id"] != user_id or prior["client_id"] != credentials["client_id"]):
        raise SetupError("Another account is connected. Disconnect it first.")
    if FOLDER.is_symlink() or (FOLDER.exists() and not FOLDER.is_dir()):
        raise SetupError("Move the existing file or link named DriveDrop out of your home folder first.")
    if REHEARSAL and not prior and FOLDER.is_mount():
        raise SetupError("The previous demo is still mounted. Close open files and try again.")
    FOLDER.mkdir(mode=0o700, exist_ok=True)
    with closing(Drive(credentials["access_token"], lambda: auth.refresh(credentials))) as drive:
        layout = {}
        if can_edit(credentials):
            root_id = drive.root_id()
            if prior and not my_drive(prior):
                # Leave existing paths tied to their old parent until the worker
                # can upgrade the local journal before starting the mount.
                root_id = prior["root_id"]
            else:
                if prior and root_id != prior["root_id"]:
                    raise SetupError("The connected My Drive changed. Check the signed-in account.")
                layout = {"layout": "my-drive"}
                if prior and "journal_root_id" in prior:
                    layout["journal_root_id"] = prior["journal_root_id"]
        elif prior:
            if my_drive(prior):
                raise SetupError("Please allow full Drive access to keep your current folder.")
            root_id = prior["root_id"]
            drive.snapshot(root_id)
        else:
            root_id = drive.ensure_root()
    key = prior["key"] if prior else str(uuid.uuid4())
    cfg = {**layout, "key": key, "user_id": user_id, "email": email, "root_id": root_id,
           "client_id": credentials["client_id"], "paused": True,
           "browse": credentials.get("browse") is True, "edit": credentials.get("edit") is True}
    if REHEARSAL and not prior:
        _check_demo_account(cfg)
    if prior:
        pause()
    auth.save(key, credentials)
    try:
        if REHEARSAL:
            write(STATE / "demo-folder.json", {"journal": journal_path(cfg).name})
        write(CONFIG, cfg)
    except Exception:
        if not prior:
            auth.forget(key)
        raise
    if not prior:
        STATUS.unlink(missing_ok=True)
    start()


def can_browse(cfg):
    # The existing Google Cloud CLI grant already permits reading Drive.
    return cfg.get("client_id") == cloud.CLIENT or cfg.get("browse") is True


def can_edit(cfg):
    return cfg.get("client_id") == cloud.CLIENT or (
        cfg.get("browse") is True and cfg.get("edit") is True)


def my_drive(cfg):
    return can_edit(cfg) and cfg.get("layout") == "my-drive"


def journal_path(cfg):
    root = cfg.get("journal_root_id", cfg["root_id"])
    label = json.dumps([cfg["user_id"], cfg["client_id"], root]).encode()
    return STATE / (hashlib.sha256(label).hexdigest() + ".db")


def _write_guard(cfg):
    fields = ("key", "user_id", "client_id", "root_id", "journal_root_id", "layout")
    expected = tuple(cfg.get(field) for field in fields)
    access = can_browse(cfg), can_edit(cfg)

    def check():
        current = read(CONFIG)
        if (current.get("paused") is not False
                or tuple(current.get(field) for field in fields) != expected
                or (can_browse(current), can_edit(current)) != access):
            raise SetupError("DriveDrop was paused or the connection changed. Check your account before syncing.")
    return check


def open_session(cfg):
    credentials = auth.load(cfg["key"])
    if (credentials["client_id"] != cfg["client_id"] or can_browse(cfg) != can_browse(credentials)
            or can_edit(cfg) != can_edit(credentials)):
        raise SetupError("Your Google connection changed. Sign in again to continue.")

    def refresh_token():
        return auth.refresh(credentials)
    drive = Drive(refresh_token(), refresh_token)
    drive.before_write = _write_guard(cfg)
    try:
        user_id, _ = drive.account()
        if user_id != cfg["user_id"]:
            raise SetupError("The signed-in account changed. Reconnect before sharing files.")
        return drive
    except Exception:
        drive.close()
        raise


class Worker:
    def __init__(self, cfg, mount=None, *, upgrade=False):
        self.cfg = cfg
        self.upgrade = upgrade
        self.mount = mount
        self.journal = Journal(journal_path(cfg))
        self.drive = None
        self.status = read(STATUS)

    def open_drive(self):
        self.drive = open_session(self.cfg)

    def update(self, phase, detail=""):
        self.status.update(phase=phase, detail=detail, timestamp=time.time())
        if phase in ("Uploaded", "Downloaded", "Moved", "Trashed", "Created"):
            recent = self.status.get("recent", [])
            self.status["recent"] = [[phase, detail, time.time()]] + recent[:3]
        if phase == "Ready":
            self.status["last_ok"] = time.time()
        write(STATUS, self.status)

    def step(self):
        try:
            recent = self.journal.db.execute(
                "SELECT rowid,action,name,stamp FROM activity ORDER BY rowid DESC LIMIT 4").fetchall()
            if recent:
                self.status["recent"] = ([list(r[1:]) for r in recent] + self.status.get("recent", []))[:4]
                self.journal.db.execute("DELETE FROM activity WHERE rowid<=?", (recent[0][0],))
            self.update("Checking")
            if self.drive is None:
                self.open_drive()
            if self.upgrade and can_edit(self.cfg) and not my_drive(self.cfg):
                from . import layout
                self.cfg = layout.upgrade(self.cfg, self.journal, self.drive, self.mount.fd)
                # Only the verified, committed layout transition changes the active root.
                self.drive.before_write = _write_guard(self.cfg)
            browse = can_browse(self.cfg)
            mount_error = self.mount.check() if self.mount else None
            # Only an explicit full Drive connection can write existing files.
            from .edits import Reconciler
            edits = Reconciler(self.cfg) if can_edit(self.cfg) else None
            exchange = Exchange(self.drive, FOLDER, self.cfg["root_id"], self.journal, self.update,
                                on_demand=browse, edits=edits, local_fd=self.mount.fd if self.mount else None)
            sent, _, waiting = exchange.run()
            if sent or exchange.confirmations_changed:
                (STATE / "emblems").touch(mode=0o600)
            if mount_error:
                raise SetupError(mount_error)
            if waiting:
                self.update("Waiting", "Waiting for files to finish copying")
                return 5
            self.update("Ready")
        except Exception as exc:
            if self.drive is not None:
                self.drive.close()
                self.drive = None
            self.update("Retrying", message(exc))
        return 30

    def close(self):
        if self.drive is not None:
            self.drive.close()
        self.journal.close()


def background():
    os.umask(0o077)
    cfg = read(CONFIG)
    if not cfg or cfg["paused"]:
        return 0
    with (STATE / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0

        def stopped(*args):
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, stopped)
        try:
            manager = native.Mount(cfg, FOLDER) if can_browse(cfg) else nullcontext()
            with manager as mount, closing(Worker(cfg, mount, upgrade=True)) as worker:
                while True:
                    WAKE.unlink(missing_ok=True)
                    delay = worker.step()
                    deadline = time.monotonic() + delay
                    while not WAKE.exists() and (remaining := deadline - time.monotonic()) > 0:
                        time.sleep(min(2, remaining))
        except native.MountError as exc:
            write(STATUS, {"phase": "Retrying", "detail": str(exc), "timestamp": time.time()})
            return 1
