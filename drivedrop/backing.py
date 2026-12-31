# SPDX-FileCopyrightText: 2026 DriveDrop contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Linux operations relative to a local directory opened before mounting DriveDrop."""
from contextlib import contextmanager
import ctypes as C
import errno
import os
import stat


_libc = C.CDLL(None, use_errno=True)
_AT_EMPTY_PATH = 0x1000
_RENAME_NOREPLACE = 1
# Linux uapi/linux/openat2.h. NO_XDEV also blocks bind mounts of the same device.
_RESOLVE = 0x01 | 0x04 | 0x08  # NO_XDEV | NO_SYMLINKS (includes magic links) | BENEATH
_REGULAR = 1 << 32  # OPENAT2_REGULAR, Linux 7.2+
_HIDDEN = (errno.ENOENT, errno.ELOOP, errno.EXDEV, errno.ENOTDIR, errno.ESTALE)


def _fail(code):
    raise OSError(code, os.strerror(code))


def _check(result):
    if result < 0:
        _fail(C.get_errno())
    return result


def _path(parts, *, allow_root=False):
    if not isinstance(parts, tuple) or (not parts and not allow_root):
        _fail(errno.EINVAL)
    for name in parts:
        if (not isinstance(name, str) or name in ("", ".", "..")
                or "/" in name or "\0" in name):
            _fail(errno.EINVAL)
    try:
        return os.fsencode("/".join(parts) or ".")
    except UnicodeEncodeError:
        _fail(errno.EINVAL)


def _openat(directory, path, flags, mode=0):
    # open_how is three unsigned 64-bit words. Fedora's older glibc versions
    # lack openat2(), but their kernels expose it via syscall 437.
    how = (C.c_uint64 * 3)(flags | os.O_CLOEXEC, mode, _RESOLVE)
    if hasattr(_libc, "openat2"):
        return _check(_libc.openat2(directory, path, how, C.sizeof(how)))
    return _check(_libc.syscall(437, directory, path, how, C.sizeof(how)))


@contextmanager
def _held(fd):
    try:
        yield fd
    finally:
        os.close(fd)


def _local(fd):
    info = os.fstat(fd)
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        _fail(errno.ENOENT)
    return info


def _existing(directory, path, flags):
    try:
        return _openat(directory, path, flags | _REGULAR)
    except OSError as exc:
        if exc.errno != errno.EINVAL:
            raise
    # On older kernels pin the inode without opening a device or FIFO.
    # Never truncate on the second lookup until the identities match.
    with _held(_openat(directory, path, os.O_PATH)) as pin:
        info = _local(pin)
        if stat.S_ISDIR(info.st_mode):
            _fail(errno.EISDIR)
        fd = _openat(directory, path, (flags & ~os.O_TRUNC) | os.O_NONBLOCK | os.O_NOCTTY)
        try:
            if not os.path.samestat(info, os.fstat(fd)):
                _fail(errno.ESTALE)
            if flags & os.O_TRUNC:
                os.ftruncate(fd, 0)
            return fd
        except BaseException:
            os.close(fd)
            raise


class Backing:
    """Borrow root_fd. The caller owns the descriptors returned by open and create."""

    def __init__(self, root_fd: int):
        if not stat.S_ISDIR(os.fstat(root_fd).st_mode):
            _fail(errno.ENOTDIR)
        self.root_fd = root_fd

    @contextmanager
    def _parent(self, parts):
        # Resolve the entire parent once. The *at operations below only ever
        # see an already pinned directory and one final, non-followed name.
        path = _path(parts)
        parent, _, name = path.rpartition(b"/")
        with _held(_openat(self.root_fd, parent or b".", os.O_PATH | os.O_DIRECTORY)) as fd:
            yield fd, name

    def stat(self, parts) -> os.stat_result:
        try:
            with _held(_openat(self.root_fd, _path(parts, allow_root=True), os.O_PATH)) as fd:
                return _local(fd)
        except OSError as exc:
            if exc.errno not in _HIDDEN:
                raise
            _fail(errno.ENOENT)

    def names(self, parts) -> list[str]:
        return list(self.entry_types(parts))

    def entry_types(self, parts) -> dict[str, int]:
        """Use the pinned, validated child descriptor for both filtering and type."""
        path = _path(parts, allow_root=True)
        entries = {}
        with _held(_openat(self.root_fd, path, os.O_RDONLY | os.O_DIRECTORY)) as fd:
            for name in os.listdir(fd):
                try:
                    with _held(_openat(fd, os.fsencode(name), os.O_PATH)) as child:
                        kind = stat.S_IFMT(_local(child).st_mode)
                except OSError as exc:
                    if exc.errno not in _HIDDEN:
                        raise
                    continue
                entries[name] = kind
        return entries

    def open(self, parts, flags) -> int:
        if flags & (os.O_CREAT | os.O_EXCL | os.O_DIRECTORY | os.O_PATH):
            _fail(errno.EINVAL)
        flags &= os.O_ACCMODE | os.O_TRUNC | os.O_APPEND
        access = flags & os.O_ACCMODE
        if access == os.O_ACCMODE or (flags & os.O_TRUNC and access == os.O_RDONLY):
            _fail(errno.EINVAL)
        return _existing(self.root_fd, _path(parts), flags)

    def create(self, parts, mode) -> int:
        return _openat(self.root_fd, _path(parts), os.O_RDWR | os.O_CREAT | os.O_EXCL,
                       mode & 0o777)

    def mkdir(self, parts, mode):
        with self._parent(parts) as (fd, name):
            os.mkdir(name, mode & 0o777, dir_fd=fd)

    def unlink(self, parts):
        with self._parent(parts) as (fd, name):
            with _held(_openat(fd, name, os.O_PATH)) as target:
                if stat.S_ISDIR(_local(target).st_mode):
                    _fail(errno.EISDIR)
                os.unlink(name, dir_fd=fd)

    def rmdir(self, parts):
        with self._parent(parts) as (fd, name):
            with _held(_openat(fd, name, os.O_PATH | os.O_DIRECTORY)):
                os.rmdir(name, dir_fd=fd)

    def rename(self, oldparts, newparts):
        with self._parent(oldparts) as (oldfd, old), self._parent(newparts) as (newfd, new):
            with _held(_openat(oldfd, old, os.O_PATH)) as source:
                _local(source)
                _check(_libc.renameat2(oldfd, old, newfd, new, _RENAME_NOREPLACE))

    def move_tree(self, oldparts, target, newparts, expected):
        """Move an entire pinned directory without following any of its children."""
        with self._parent(oldparts) as (src, old), target._parent(newparts) as (dst, new):
            with _held(_openat(src, old, os.O_PATH | os.O_DIRECTORY)) as pin:
                if not os.path.samestat(os.fstat(pin), expected):
                    _fail(errno.ESTALE)
                _check(_libc.renameat2(src, old, dst, new, _RENAME_NOREPLACE))

    def transfer(self, oldparts, target, newparts, expected):
        """Move only the pinned regular file and never replace a destination."""
        with self._parent(oldparts) as (src, old), target._parent(newparts) as (dst, new):
            with _held(_openat(src, old, os.O_PATH)) as pin:
                info = _local(pin)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or not os.path.samestat(info, expected)
                        or info.st_ctime_ns != expected.st_ctime_ns):
                    _fail(errno.ESTALE)
                _check(_libc.renameat2(src, old, dst, new, _RENAME_NOREPLACE))

    def replace(self, oldparts, target, newparts, expected):
        """Publish an editor save only over the pinned regular file."""
        with self._parent(oldparts) as (src, old), target._parent(newparts) as (dst, new):
            with _held(_openat(src, old, os.O_PATH)) as staged:
                if not stat.S_ISREG(_local(staged).st_mode):
                    _fail(errno.EINVAL)
                current = os.stat(new, dir_fd=dst, follow_symlinks=False)
                if not os.path.samestat(current, expected) or current.st_ctime_ns != expected.st_ctime_ns:
                    _fail(errno.ESTALE)
                os.replace(old, new, src_dir_fd=src, dst_dir_fd=dst)

    def utimens(self, parts, ns_tuple):
        with _held(_openat(self.root_fd, _path(parts), os.O_PATH)) as fd:
            _local(fd)
            times = None
            if ns_tuple is not None:
                atime, mtime = ns_tuple
                times = (C.c_long * 4)(*divmod(atime, 10**9), *divmod(mtime, 10**9))
            _check(_libc.utimensat(fd, b"", times, _AT_EMPTY_PATH))

    def chmod(self, parts, mode):
        with _held(_openat(self.root_fd, _path(parts), os.O_PATH)) as fd:
            _local(fd)
            _check(_libc.fchmodat(fd, b"", mode & 0o777, _AT_EMPTY_PATH))
