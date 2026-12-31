# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Keep a handle to the local upload folder while a child mounts Drive over it."""

import os
from pathlib import Path
import re
import subprocess
import sys
import time

from . import marker, profile


_STARTUP = 15
_COOLDOWN = 60
_FAILED = "Could not mount DriveDrop. Check FUSE access. Local uploads will continue."
_UNSAFE = "DriveDrop needs its original local folder. Check for a link or another mount."
_BUSY = "Could not release the previous DriveDrop mount. Close files in DriveDrop and retry."


class MountError(RuntimeError):
    """A safe error for the worker status display."""


def _mountinfo():
    return Path("/proc/self/mountinfo").read_bytes()


def _mounted(folder):
    """Return the mount ID only for an unambiguous DriveDrop mount by this user.

    Reading the mount table avoids touching a disconnected or blocked FUSE server.
    Reject mounts inside the upload tree too, since the worker traverses it.
    """
    target = os.fsencode(folder)
    owner = b"user_id=" + str(os.getuid()).encode()
    found = None
    try:
        lines = _mountinfo().splitlines()
        if not lines:
            raise MountError(_UNSAFE)
        for line in lines:
            fields = line.split()
            path = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), fields[4])
            if path.startswith(target + b"/"):
                raise MountError(_UNSAFE)
            if path != target:
                continue
            separator = fields.index(b"-", 6)
            fstype, source, options = fields[separator + 1:separator + 4]
            users = [p for p in options.split(b",") if p.startswith(b"user_id=")]
            if (found is not None or fields[3] != b"/" or fstype != b"fuse.drivedrop"
                    or source != b"DriveDrop" or users != [owner]):
                raise MountError(_UNSAFE)
            found = int(fields[0])
    except (OSError, ValueError, IndexError):
        raise MountError(_UNSAFE) from None
    return found


def _detach(folder, expected):
    """Use lazy unmount only for the same verified mount, never a replacement."""
    current = _mounted(folder)
    if current is None:
        return
    if current != expected:
        raise MountError(_UNSAFE)
    try:
        subprocess.run(
            ["/usr/bin/fusermount", "-u", "-z", str(folder)], timeout=5,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise MountError(_BUSY) from None
    if _mounted(folder) is not None:
        raise MountError(_BUSY)


class Mount:
    def __init__(self, cfg, folder):
        # Configuration and credentials stay out of the child's command line.
        # The child checks its own current connection after startup.
        self.folder = Path(folder)
        self.fd = self.child = self.mount_id = None
        self.retry_at = 0
        self.error = None

    def __enter__(self):
        try:
            # Resolve only the parent. Never follow a link at the mount point.
            self.folder = self.folder.parent.resolve(strict=True) / self.folder.name
            stale = _mounted(self.folder)
            if stale is not None:
                _detach(self.folder, stale)
            self.fd = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            self._verify_local()
            marker.remove(self.folder)
            return self
        except OSError:
            self._close_fd()
            raise MountError(_UNSAFE) from None
        except BaseException:
            self._close_fd()
            raise

    def _verify_local(self):
        if _mounted(self.folder) is not None:
            raise MountError(_UNSAFE)
        backing = os.fstat(self.fd)
        current = self.folder.lstat()
        if backing.st_uid != os.getuid() or not os.path.samestat(backing, current):
            raise MountError(_UNSAFE)

    def _close_fd(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _stop(self):
        child = self.child
        if child is None:
            return
        # Let libfuse and auto_unmount release the filesystem first. A killed
        # child may leave a disconnected mount, so verify the table again.
        try:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=2)
        finally:
            current = _mounted(self.folder)
            if current is not None:
                _detach(self.folder, self.mount_id if self.mount_id is not None else current)
        self.child = self.mount_id = None

    def check(self):
        """Only report success for a live child and its verified DriveDrop mount."""
        now = time.monotonic()
        if now < self.retry_at:
            return self.error
        try:
            if self.child is None:
                self._verify_local()
                self.child = subprocess.Popen(
                    [sys.executable, "-Es", str(Path(__file__).resolve().parent.parent),
                     *profile.arguments(), "--native-mount", str(self.fd)],
                    pass_fds=(self.fd,), cwd="/", stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )

            # Popen can succeed even if importing fuse or mounting fails immediately.
            # Poll the mount table without touching a potentially blocked filesystem.
            deadline = now + _STARTUP
            while True:
                current = _mounted(self.folder)
                if self.child.poll() is not None:
                    break
                if current is not None:
                    if self.mount_id is not None and self.mount_id != current:
                        raise MountError(_UNSAFE)
                    self.mount_id = current
                    self.error = None
                    self.retry_at = 0
                    return None
                remaining = deadline - time.monotonic()
                if self.mount_id is not None or remaining <= 0:
                    break
                time.sleep(min(0.1, remaining))

            self._stop()
            raise MountError(_FAILED)
        except (MountError, OSError, subprocess.TimeoutExpired) as exc:
            self.error = str(exc) if isinstance(exc, MountError) else _FAILED
            self.retry_at = time.monotonic() + _COOLDOWN
            return self.error

    def __exit__(self, kind, value, traceback):
        try:
            self._stop()
        except (MountError, OSError, subprocess.TimeoutExpired):
            # An unsafe replacement must stay in place. A verified stale mount
            # can be retried at the next startup under the worker lock.
            if kind is None:
                raise MountError(_BUSY) from None
        finally:
            self._close_fd()
