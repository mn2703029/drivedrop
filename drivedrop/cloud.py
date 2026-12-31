# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Optional Google Cloud CLI browser login. Never share an existing CLI configuration."""
import base64
import os
from pathlib import Path
import subprocess
import tempfile
import time

from . import auth, helper

CLIENT = "google-cloud-cli"
# The CLI owns these files. Store an opaque snapshot of the private profile in
# Secret Service. Leave short-lived access token caches and logs in runtime storage.
_PROFILE = ("active_config", "configurations/config_default", "credentials.db", "credentials.db-wal")
_LIMIT = 2 * 1024 * 1024
_INVALID = "Google’s sign-in profile is incomplete. Please sign in again."


def _environment(folder):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ("CLOUDSDK_", "GOOGLE_", "GCLOUD_", "PYTHON", "GCE_", "DEVSHELL_"))}
    env.update({
        "CLOUDSDK_CONFIG": str(folder),
        "CLOUDSDK_COMPONENT_MANAGER_DISABLE_UPDATE_CHECK": "true",
        "CLOUDSDK_CORE_DISABLE_USAGE_REPORTING": "true",
        "CLOUDSDK_CORE_DISABLE_PROMPTS": "true",
        "CLOUDSDK_CORE_DISABLE_FILE_LOGGING": "true",
        "CLOUDSDK_CORE_DISABLE_COLOR": "true",
        "PATH": "/usr/bin:/bin",
        "BROWSER": "/usr/bin/xdg-open %s",
        "PYTHONNOUSERSITE": "1",
    })
    return env


def _command(exe, folder, *, login=False, cancel=None):
    args = ([str(exe), "auth", "login", "--enable-gdrive-access", "--launch-browser",
             "--brief", "--force", "--quiet"] if login else
            [str(exe), "auth", "print-access-token", "--quiet"])
    auth._check_cancel(cancel)
    try:
        proc = subprocess.Popen(args, cwd=folder, env=_environment(folder),
                                stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL if login else subprocess.PIPE)
    except OSError:
        raise auth.AuthError("Couldn’t start Google Cloud CLI. Check the installation.") from None
    try:
        deadline = time.monotonic() + (300 if login else 60)
        while True:
            auth._check_cancel(cancel)
            if time.monotonic() > deadline:
                raise auth.AuthError("Google sign-in timed out. Try again when you’re online.")
            try:
                output, _ = proc.communicate(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                continue
        auth._check_cancel(cancel)
        if proc.returncode:
            if login:
                raise auth.AuthError("Google sign-in didn’t finish. Try again or use limited access.")
            raise auth.AuthError("Couldn’t renew Google access. Check your connection or sign in again.")
        if not login:
            try:
                token = output.decode("ascii").strip()
            except UnicodeError:
                raise auth.AuthError(_INVALID) from None
            if not auth._valid(token):
                raise auth.AuthError(_INVALID)
            return token
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if proc.stdout is not None:
            proc.stdout.close()


def _snapshot(folder):
    profile = {}
    for name in _PROFILE:
        path = folder / name
        if path.is_file():
            if path.is_symlink() or path.stat().st_size > _LIMIT:
                raise auth.AuthError(_INVALID)
            profile[name] = base64.b64encode(path.read_bytes()).decode("ascii")
    validate(profile)
    return profile


def validate(profile):
    if (not isinstance(profile, dict) or not set(profile).issubset(_PROFILE)
            or not profile.get("credentials.db") or not profile.get("configurations/config_default")
            or not all(isinstance(b, str) and len(b) <= _LIMIT * 2 for b in profile.values())):
        raise auth.AuthError(_INVALID)


def _restore(folder, profile):
    validate(profile)
    for name, encoded in profile.items():
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise auth.AuthError(_INVALID) from None
        if len(data) > _LIMIT:
            raise auth.AuthError(_INVALID)
        path = folder / name
        path.parent.mkdir(mode=0o700, exist_ok=True)
        with os.fdopen(os.open(path, os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o600), "wb") as f:
            f.write(data)


def authorize(cancel, progress):
    """Called exclusively after the separate Cloud CLI permission notice."""
    exe = helper.executable(install=True, cancel=cancel, progress=progress)
    with tempfile.TemporaryDirectory(dir=auth._runtime_directory(), prefix="drivedrop-cloud-") as path:
        folder = Path(path)
        progress("Choose your Google account in the browser and review the permissions.")
        _command(exe, folder, login=True, cancel=cancel)
        progress("Checking your Google Drive connection…")
        token = _command(exe, folder, cancel=cancel)
        return {"client_id": CLIENT, "profile": _snapshot(folder), "access_token": token}


def refresh(credentials):
    exe = helper.executable()
    with tempfile.TemporaryDirectory(dir=auth._runtime_directory(), prefix="drivedrop-cloud-") as path:
        folder = Path(path)
        _restore(folder, credentials["profile"])
        return _command(exe, folder)
