# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""One local, non-executable file that Files can open in DriveDrop."""
from contextlib import contextmanager
import os
import stat

NAME = "Browse Google Drive"
_CONTENT = b"DriveDrop browser link v1\nOpen this file with DriveDrop to browse Google Drive.\n"


@contextmanager
def _directory(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


def _matches(directory):
    info = os.stat(NAME, dir_fd=directory, follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size != len(_CONTENT)):
        return False
    # A name could change between stat and open. Never follow a link or block on a FIFO.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(NAME, flags, dir_fd=directory), "rb") as handle:
        if not os.path.samestat(info, os.fstat(handle.fileno())):
            return False
        if handle.read(len(_CONTENT) + 1) != _CONTENT:
            return False
        current = os.stat(NAME, dir_fd=directory, follow_symlinks=False)
        return os.path.samestat(info, current) and info.st_ctime_ns == current.st_ctime_ns


def is_marker(folder) -> bool:
    """Accept only the fixed local data file. Its contents never specify an action or path."""
    try:
        with _directory(folder) as directory:
            return _matches(directory)
    except OSError:
        return False


def ensure(folder) -> bool:
    """Publish a complete marker without replacing an existing file or creating the root."""
    try:
        with _directory(folder) as directory:
            try:
                return _matches(directory)
            except FileNotFoundError:
                pass

            temp = f".drivedrop-{os.urandom(12).hex()}.part"
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as handle:
                    os.fchmod(handle.fileno(), 0o600)
                    handle.write(_CONTENT)
                try:
                    os.link(temp, NAME, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                except FileExistsError:
                    return _matches(directory)
            finally:
                os.unlink(temp, dir_fd=directory)
            return True
    except OSError:
        return False


def remove(folder) -> bool:
    """Remove the local marker only if its content, type, ownership and permissions match."""
    try:
        with _directory(folder) as directory:
            if _matches(directory):
                os.unlink(NAME, dir_fd=directory)
                return True
    except OSError:
        pass
    return False
