# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Google Desktop OAuth clients and PKCE. Run these blocking calls on a worker thread."""

import base64
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time
from urllib.parse import parse_qs, urlencode

import requests
from gi.repository import Gio, GLib

from .auth import AuthError, desktop_scopes, oauth_request, validate_desktop_grant


_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN = "https://oauth2.googleapis.com/token"
_WAIT = 300
_CLIENT_ERROR = "Choose the Google OAuth JSON downloaded for a Desktop app."
INSTALL_ERROR = "This copy of DriveDrop cannot connect to Google. Reinstall the official DriveDrop package."
_PUBLISHER_PROJECT = "drivedrop-519314"
_PUBLISHER_ID = re.compile(r"218985830250-[A-Za-z0-9_-]+\.apps\.googleusercontent\.com")
_PUBLISHER_ERROR = "Run DriveDrop’s private setup with the Desktop registration for the DriveDrop project."


def _valid(value):
    return isinstance(value, str) and bool(value) and value.isascii() and (
        value.isprintable() and " " not in value
    )


def publisher_id(value):
    return isinstance(value, str) and bool(_PUBLISHER_ID.fullmatch(value))


def publisher_fields(raw, *, provisioned=False):
    """Validate the original Google Desktop download or a minimal provisioned copy."""
    try:
        if not isinstance(raw, bytes) or len(raw) > 65536:
            raise ValueError
        obj = json.loads(raw)
        if not isinstance(obj, dict) or set(obj) != {"installed"}:
            raise ValueError
        source = obj["installed"]
        if not isinstance(source, dict):
            raise ValueError
        fields = {k: source[k] for k in ("project_id", "client_id", "client_secret")}
        if (fields["project_id"] != _PUBLISHER_PROJECT or not publisher_id(fields["client_id"])
                or not _valid(fields["client_secret"])
                or {"refresh_token", "access_token", "id_token"}.intersection(source)
                or (provisioned and source != fields)):
            raise ValueError
    except (ValueError, TypeError, KeyError, RecursionError):
        raise AuthError(_PUBLISHER_ERROR) from None
    return fields


def _private_client(path):
    # Check the open directory and file, then parse only the bytes we checked.
    # No downloaded endpoints, login tokens or alternate app configurations.
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY
    try:
        parent = os.open(path.parent, flags | os.O_DIRECTORY)
        try:
            info = os.fstat(parent)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise AuthError(_PUBLISHER_ERROR)
            with os.fdopen(os.open(path.name, flags, dir_fd=parent), "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                        or info.st_size > 65536):
                    raise AuthError(_PUBLISHER_ERROR)
                cfg = publisher_fields(stream.read(65537), provisioned=True)
        finally:
            os.close(parent)
    except OSError:
        raise AuthError(_PUBLISHER_ERROR) from None
    return {"client_id": cfg["client_id"], "client_secret": cfg["client_secret"]}


def bundled_client(path):
    """A package resource may be world-readable, unlike private setup files."""
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
    try:
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_size > 65536
                    or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022):
                raise AuthError(INSTALL_ERROR)
            fields = publisher_fields(stream.read(65537), provisioned=True)
    except (AuthError, OSError):
        raise AuthError(INSTALL_ERROR) from None
    return {key: fields[key] for key in ("client_id", "client_secret")}


def _read_client(path):
    # Only take the app credentials from the file, never URLs or tokens.
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
                raise AuthError(_CLIENT_ERROR)
            data = json.loads(stream.read(65536))["installed"]
        client_id, secret = data["client_id"], data.get("client_secret")
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise AuthError(_CLIENT_ERROR) from None
    if not (_valid(client_id) and client_id.endswith(".apps.googleusercontent.com")
            and ("client_secret" not in data or _valid(secret))):
        raise AuthError(_CLIENT_ERROR)
    client = {"client_id": client_id}
    if secret:
        client["client_secret"] = secret
    return client


def _check_cancel(cancel):
    if cancel.is_set():
        raise AuthError("Sign-in canceled.")


def _browser_code(client_id, challenge, cancel, scopes):
    state = secrets.token_urlsafe(32)
    code = None

    class Callback(BaseHTTPRequestHandler):
        timeout = 1

        def log_message(self, *args):
            pass  # The request line contains a one-time code.

        def do_GET(self):
            nonlocal code
            route, _, query = self.path.partition("?")
            try:
                params = parse_qs(query, keep_blank_values=True, max_num_fields=32)
            except ValueError:
                params = {}
            if (route != "/" or self.headers.get("Host") != host or
                    params.get("state") != [state]):
                self.send_error(400, "Invalid sign-in request")
                return
            values = params.get("code", [])
            if "error" in params or len(values) != 1 or not _valid(values[0]):
                code = ""
                title = "Sign-in canceled"
            else:
                code = values[0]
                title = "Return to DriveDrop"
            # Replace the callback URL in browser history without loading any
            # other resource or echoing the OAuth query into the response.
            nonce = secrets.token_urlsafe(20)
            html = (
                '<!doctype html><html lang="en"><meta charset="utf-8">'
                f'<script nonce="{nonce}">history.replaceState(null,"","/")</script>'
                '<meta name="color-scheme" content="light dark"><title>DriveDrop</title>'
                '<style>body{font:1.1rem system-ui;text-align:center;margin:18vh 1em}</style>'
                f'<h1>{title}</h1><p>You can close this tab and continue in DriveDrop.</p></html>'
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(html)

    try:
        server = HTTPServer(("127.0.0.1", 0), Callback)
    except OSError:
        raise AuthError("Could not open a local sign-in port. Try again.") from None
    with server:
        server.timeout = 0.2
        host = f"127.0.0.1:{server.server_port}"
        redirect = f"http://{host}/"
        url = _AUTHORIZE + "?" + urlencode({
            "client_id": client_id, "redirect_uri": redirect, "response_type": "code",
            "scope": " ".join(scopes), "access_type": "offline", "prompt": "consent select_account",
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        })
        try:
            launched = Gio.AppInfo.launch_default_for_uri(url, None)
        except GLib.Error:
            launched = False
        if not launched:
            raise AuthError("Set a default web browser and try signing in again.")
        deadline = time.monotonic() + _WAIT
        while code is None:
            _check_cancel(cancel)
            if time.monotonic() >= deadline:
                raise AuthError("Sign-in timed out. Try connecting again.")
            server.handle_request()
        if not code:
            raise AuthError("Google sign-in was declined. Allow DriveDrop access to continue.")
        return code, redirect


def _exchange(data):
    try:
        response = requests.post(_TOKEN, data=data, timeout=(6, 20), allow_redirects=False,
                                 auth=oauth_request)
    except requests.RequestException:
        raise AuthError("Could not reach Google. Check your internet connection.") from None
    if response.status_code == 429 or response.status_code >= 500:
        raise AuthError("Google sign-in is temporarily unavailable. Try again later.")
    try:
        result = response.json()
    except (ValueError, RecursionError):
        result = None
    if not isinstance(result, dict):
        raise AuthError("Unexpected response from Google. Check your connection and try again.")
    if result.get("error") in ("invalid_client", "deleted_client", "unauthorized_client"):
        raise AuthError("Google rejected the sign-in for this app. Check for a DriveDrop update and try again.")
    if response.status_code != 200 or not _valid(result.get("access_token")):
        raise AuthError("Google could not authorize DriveDrop. Reconnect your Google account.")
    return result


def authorize(path: Path, cancel: threading.Event, browse: bool = False, *,
              private=False, bundled=False, expected_client=None) -> dict:
    """Request per-file access for Personal setup or full Drive access for a publisher."""
    _check_cancel(cancel)
    scopes = desktop_scopes(browse)
    if bundled:
        if not browse or private:
            raise AuthError(INSTALL_ERROR)
        client = bundled_client(path)
    elif private:
        if not browse:
            raise AuthError(_PUBLISHER_ERROR)
        client = _private_client(path)
    else:
        client = _read_client(path)
    if expected_client is not None and client["client_id"] != expected_client:
        raise AuthError("Use the original sign-in method to keep sharing the same folder.")
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    code, redirect = _browser_code(client["client_id"], challenge, cancel, scopes)
    _check_cancel(cancel)
    result = _exchange({
        **client, "grant_type": "authorization_code", "code": code,
        "code_verifier": verifier, "redirect_uri": redirect,
    })
    _check_cancel(cancel)
    validate_desktop_grant(result, scopes)
    if not _valid(result.get("refresh_token")):
        raise AuthError("Google did not grant background access. Reconnect and allow access.")
    credentials = {**client, "refresh_token": result["refresh_token"], "access_token": result["access_token"]}
    if browse:
        credentials["browse"] = True
        credentials["edit"] = True
    return credentials
