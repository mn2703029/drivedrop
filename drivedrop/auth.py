# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Google sign-in, keyring storage and renewal. Run blocking calls on a worker thread."""

import configparser
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import threading
import time

import gi
import requests

gi.require_version("Secret", "1")
from gi.repository import GLib, Secret


CLIENT_ID = "rclone-drive-file"
_RCLONE = "/usr/bin/rclone"
_WAIT = 300
_REFRESH_WAIT = 60
_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth?prompt=consent%20select_account"
_SCHEMA = Secret.Schema.new(
    "org.drivedrop.DriveDrop", Secret.SchemaFlags.NONE,
    {"connection": Secret.SchemaAttributeType.STRING},
)
_KEYRING_ERROR = "Unlock your desktop keyring and try again."
_RUNTIME_ERROR = "DriveDrop needs a private desktop session. Log out and back in, then retry."
_RECONNECT = "Missing sign-in details. Reconnect your Google account."
_FILE = "https://www.googleapis.com/auth/drive.file"
_READ = "https://www.googleapis.com/auth/drive.readonly"
_DRIVE = "https://www.googleapis.com/auth/drive"


class AuthError(RuntimeError):
    """A safe message for the user. Never display raw OAuth responses."""


def desktop_scopes(browse: bool) -> tuple[str, ...]:
    """Only an explicit publisher sign-in requests full Drive access."""
    if not isinstance(browse, bool):
        raise AuthError(_RECONNECT)
    return (_DRIVE,) if browse else (_FILE,)


def validate_desktop_grant(result: dict, expected: tuple[str, ...]) -> None:
    # Some older limited-access responses omit the scope field. Always require
    # explicit confirmation for a Drive-wide grant.
    if expected == (_FILE,) and "scope" not in result:
        return
    granted = result.get("scope")
    if not isinstance(granted, str) or set(granted.split()) != set(expected):
        raise AuthError("Google granted different Drive permissions. Reconnect and review access.")


def _valid(value):
    return (isinstance(value, str) and bool(value) and value.isascii()
            and value.isprintable() and " " not in value)


def oauth_request(request):
    """Keep unrelated HTTP login credentials out of Google token requests."""
    return request


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise AuthError("Sign-in canceled.")


def _runtime_directory():
    path = Path(os.environ.get("XDG_RUNTIME_DIR", ""))
    if not path.is_absolute():
        raise AuthError(_RUNTIME_ERROR)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise AuthError(_RUNTIME_ERROR)
    return path


def _run(config, args, cancel):
    # Keep the caller's rclone configuration, remote overrides and logs out of this session.
    env = {k: v for k, v in os.environ.items() if not k.startswith("RCLONE_")}
    _check_cancel(cancel)
    try:
        process = subprocess.Popen(
            [_RCLONE, "--config", str(config), *args], env=env, cwd=config.parent,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError:
        raise AuthError("Could not start rclone. Install your distribution’s rclone package and retry.") from None
    try:
        deadline = time.monotonic() + (_WAIT if cancel is not None else _REFRESH_WAIT)
        while True:
            _check_cancel(cancel)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AuthError("Google sign-in timed out. Check your connection and try again.")
            try:
                result = process.wait(timeout=min(0.2, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
        _check_cancel(cancel)
        if result != 0:
            if cancel is not None:
                raise AuthError("Sign-in was canceled or failed. Check your connection and try again.")
            raise AuthError("Could not refresh Google access. Check your connection or reconnect.")
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def _credentials(config):
    # Read only the result of our own command. Never import another rclone remote.
    try:
        parser = configparser.ConfigParser(interpolation=None)
        with config.open(encoding="utf-8") as stream:
            parser.read_file(stream)
        section = parser["drivedrop"]
        if (section["type"] != "drive" or section["scope"] != "drive.file"
                or section.get("client_id") or section.get("client_secret")):
            raise AuthError("Unexpected Google Drive settings. Try connecting again.")
        token = json.loads(section["token"])
        access = token["access_token"]
        if not _valid(access) or access == "expired":
            raise AuthError(_RECONNECT)
        if not _valid(token.get("refresh_token")):
            raise AuthError("Google did not grant background access. Reconnect and allow access.")
        return {"client_id": CLIENT_ID, "access_token": access, "refresh_token": token["refresh_token"]}
    except (configparser.Error, KeyError, TypeError, ValueError, RecursionError):
        raise AuthError(_RECONNECT) from None


def _rclone(cancel=None, refresh_token=None):
    # rclone rewrites its file atomically. Keep all temporary files together in
    # the user's private runtime directory and erase them after each invocation.
    try:
        with tempfile.TemporaryDirectory(dir=_runtime_directory(), prefix="drivedrop-") as folder:
            config = Path(folder) / "rclone.conf"
            with os.fdopen(os.open(config, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
                if refresh_token is None:
                    args = [
                        "config", "create", "drivedrop", "drive", "scope=drive.file",
                        "config_shared_client_id=true", "config_is_local=true",
                        "config_change_team_drive=false", f"auth_url={_AUTHORIZE}", "--no-output",
                    ]
                else:
                    # rclone needs a nonempty access_token to recognize its modern
                    # format. Force renewal before the read-only 'about' request.
                    token = json.dumps({
                        "access_token": "expired", "token_type": "Bearer",
                        "expiry": "2000-01-01T00:00:00Z", "refresh_token": refresh_token,
                    })
                    stream.write(f"[drivedrop]\ntype = drive\nscope = drive.file\ntoken = {token}\n")
                    args = ["about", "drivedrop:", "--json"]
            _run(config, args, cancel)
            return _credentials(config)
    except OSError:
        raise AuthError(_RUNTIME_ERROR) from None


def authorize(cancel: threading.Event) -> dict:
    """Open Google's sign-in page via rclone. The caller decides when to save."""
    _check_cancel(cancel)
    return _rclone(cancel=cancel)


def _persistent(credentials):
    if not isinstance(credentials, dict):
        raise AuthError(_RECONNECT)
    from . import cloud
    if credentials.get("client_id") == cloud.CLIENT:
        cloud.validate(credentials.get("profile"))
        return {"client_id": cloud.CLIENT, "profile": credentials["profile"]}
    browse = credentials.get("browse", False)
    edit = credentials.get("edit", False)
    if (not isinstance(browse, bool) or not isinstance(edit, bool)
            or (edit and not browse) or (browse and credentials.get("client_id") == CLIENT_ID)):
        raise AuthError(_RECONNECT)
    fields = ["client_id", "refresh_token"]
    if credentials.get("client_id") != CLIENT_ID:
        # Desktop OAuth grants include the app's own client credentials.
        client = credentials.get("client_id")
        if not _valid(client) or not client.endswith(".apps.googleusercontent.com"):
            raise AuthError(_RECONNECT)
        # Keep the Desktop client field when required for renewal, including
        # private publisher registrations. Older ID-only profiles remain valid.
        if "client_secret" in credentials:
            fields.append("client_secret")
    if not all(_valid(credentials.get(k)) for k in fields):
        raise AuthError(_RECONNECT)
    saved = {k: credentials[k] for k in fields}
    if browse:
        saved["browse"] = True
    if edit:
        saved["edit"] = True
    return saved


def refresh(credentials: dict) -> str:
    from . import cloud
    saved = _persistent(credentials)
    if saved["client_id"] == cloud.CLIENT:
        return cloud.refresh(saved)
    if saved["client_id"] == CLIENT_ID:
        return _rclone(refresh_token=saved["refresh_token"])["access_token"]
    # The permission flags stay local. Older publisher connections must keep
    # their original read-only and per-file grant until a new sign-in.
    browse = saved.pop("browse", False)
    edit = saved.pop("edit", False)
    scopes = (_READ, _FILE) if browse and not edit else desktop_scopes(browse)
    try:
        response = requests.post(
            "https://oauth2.googleapis.com/token", data={**saved, "grant_type": "refresh_token"},
            timeout=(6, 20), allow_redirects=False, auth=oauth_request,
        )
    except requests.RequestException:
        raise AuthError("Could not reach Google. Check your internet connection.") from None
    if response.status_code == 429 or response.status_code >= 500:
        raise AuthError("Google sign-in is temporarily unavailable. Try again later.")
    try:
        result = response.json()
    except (ValueError, RecursionError):
        result = None
    if (response.status_code != 200 or not isinstance(result, dict)
            or not _valid(result.get("access_token"))):
        raise AuthError("Google could not renew this connection. Reconnect your account.")
    validate_desktop_grant(result, scopes)
    return result["access_token"]


def save(key: str, credentials: dict) -> None:
    """Only the refresh credentials go in the desktop keyring."""
    try:
        saved = Secret.password_store_sync(
            _SCHEMA, {"connection": key}, Secret.COLLECTION_DEFAULT,
            "DriveDrop Google Drive", json.dumps(_persistent(credentials)), None,
        )
    except GLib.Error:
        raise AuthError(_KEYRING_ERROR) from None
    if not saved:
        raise AuthError(_KEYRING_ERROR)


def load(key: str) -> dict:
    try:
        raw = Secret.password_lookup_sync(_SCHEMA, {"connection": key}, None)
    except GLib.Error:
        raise AuthError(_KEYRING_ERROR) from None
    try:
        return _persistent(json.loads(raw))
    except (ValueError, TypeError, RecursionError):
        raise AuthError("Unlock your keyring or reconnect your Google account.") from None


def forget(key: str) -> None:
    attrs = {"connection": key}
    try:
        # Clear only removes unlocked items. Look up first to prompt for unlock.
        if Secret.password_lookup_sync(_SCHEMA, attrs, None) is not None:
            if not Secret.password_clear_sync(_SCHEMA, attrs, None):
                raise AuthError(_KEYRING_ERROR)
    except GLib.Error:
        raise AuthError(_KEYRING_ERROR) from None
