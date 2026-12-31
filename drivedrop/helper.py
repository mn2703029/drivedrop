# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Locate gcloud or, with explicit consent, install Google's verified Linux archive."""
from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import platform
import stat
import tarfile
import tempfile
import time
import zlib

import requests


class HelperError(RuntimeError):
    """Safe to display without leaking local paths or HTTP details."""


_SYSTEM = (Path("/usr/bin/gcloud"), Path("/usr/lib64/google-cloud-sdk/bin/gcloud"))
_VERSION = "596.0.2"
_PACKAGE = f"google-cloud-cli-{_VERSION}"
_RELEASES = "https://storage.googleapis.com/cloud-sdk-release/"
# These hashes cover the *versioned* archives, including the original gzip file name.
_ARCHIVES = {
    "x86_64": ("x86_64", 87918599, "afa23b16c3c9fafd20eaab4b538d945584d8d5696adcd4a4183f0cc878ca974b"),
    "aarch64": ("arm", 85680606, "30a6304684631dde78e612c28a341bb96428b88a119f988f026e5ed8c4212868"),
}
_INVALID = "The Google sign-in download failed verification. Try again."
_MISSING = "The Google sign-in helper is missing. Sign in again to install it."
_UNSAFE = "DriveDrop needs a private data folder owned by your desktop account."


def _root():
    data = Path(os.environ.get("XDG_DATA_HOME", ""))
    if not data.is_absolute():
        data = Path.home() / ".local" / "share"
    return data / "drivedrop"


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise HelperError("Sign-in canceled.")


def _installed(folder):
    sdk = folder / "google-cloud-sdk"
    command = sdk / "bin" / "gcloud"
    version = sdk / "VERSION"
    if (any(p.is_symlink() for p in (folder, sdk, command.parent, command, version))
            or not command.is_file() or not os.access(command, os.X_OK)
            or not version.is_file() or version.read_bytes().strip() != _VERSION.encode()):
        raise HelperError("The Google sign-in helper is incomplete. Install Google Cloud CLI and retry.")
    return command


@contextmanager
def _lock(root, cancel):
    # Lock the directory itself. No stale lockfile after a crash.
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        while True:
            _check_cancel(cancel)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)


def _download(stream, cancel, progress):
    info = _ARCHIVES.get(platform.machine())
    if not info:
        raise HelperError("Install Google Cloud CLI for this computer before signing in.")
    arch, length, digest = info
    url = f"{_RELEASES}{_PACKAGE}-linux-{arch}.tar.gz"
    progress("Downloading Google Cloud CLI…")
    _check_cancel(cancel)
    total = last = 0
    sha = hashlib.sha256()
    with requests.get(url, stream=True, timeout=(10, 30), allow_redirects=False,
                      auth=lambda request: request, headers={"Accept-Encoding": "identity"}) as response:
        if response.status_code != 200:
            raise HelperError("Could not download the Google sign-in helper. Try again later.")
        if response.headers.get("Content-Length", str(length)) != str(length):
            raise HelperError(_INVALID)
        for block in response.iter_content(chunk_size=512 * 1024):
            _check_cancel(cancel)
            total += len(block)
            if total > length:
                raise HelperError(_INVALID)
            sha.update(block)
            stream.write(block)
            percent = total * 100 // length
            if percent - last >= 5 or percent == 100:
                progress(f"Downloading Google Cloud CLI… {percent}%")
                last = percent
    if total != length or sha.hexdigest() != digest:
        raise HelperError(_INVALID)
    stream.seek(0)


def _extract(stream, stage, cancel, progress):
    progress("Preparing Google sign-in…")
    _check_cancel(cancel)

    def members(archive):
        for member in archive:
            _check_cancel(cancel)
            parts = Path(member.name).parts
            if not parts or parts[0] != "google-cloud-sdk" or ".." in parts:
                raise HelperError(_INVALID)
            yield member

    # Keep the entire extraction root together, including the SDK's internal symlinks.
    with tarfile.open(fileobj=stream, mode="r:gz") as archive:
        archive.extractall(stage, members=members(archive), filter="data")
    _installed(stage)


def executable(install=False, cancel=None, progress=lambda message: None) -> Path:
    """Locate the helper without changing anything unless installation was approved."""
    _check_cancel(cancel)
    for command in _SYSTEM:
        if command.is_file() and os.access(command, os.X_OK):
            return command

    root = _root()
    target = root / _PACKAGE
    try:
        if install:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif not root.exists():
            raise HelperError(_MISSING)
        mode = root.lstat()
        if not stat.S_ISDIR(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o077:
            raise HelperError(_UNSAFE)
        if target.exists() or target.is_symlink():
            return _installed(target)
        if not install:
            raise HelperError(_MISSING)
        if not hasattr(tarfile, "data_filter"):
            raise HelperError("Update your distribution’s Python package to install the Google sign-in helper.")
        with _lock(root, cancel):
            if target.exists() or target.is_symlink():
                return _installed(target)
            with tempfile.TemporaryDirectory(dir=root, prefix=".setup-") as scratch:
                stage = Path(scratch) / "package"
                stage.mkdir(mode=0o700)
                with tempfile.TemporaryFile(dir=scratch) as stream:
                    _download(stream, cancel, progress)
                    _check_cancel(cancel)
                    _extract(stream, stage, cancel, progress)
                _check_cancel(cancel)
                stage.rename(target)
            return _installed(target)
    except requests.RequestException:
        raise HelperError("Could not reach Google. Check your internet connection and try again.") from None
    except (tarfile.TarError, EOFError, zlib.error):
        raise HelperError(_INVALID) from None
    except OSError:
        raise HelperError("Check local disk space and folder permissions, then try again.") from None
