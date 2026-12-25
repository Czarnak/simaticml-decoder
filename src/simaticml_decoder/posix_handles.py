"""POSIX directory traversal through descriptors (``dir_fd`` and ``O_NOFOLLOW``).

The counterpart of ``windows_handles``; see ``handles`` for the shared contract.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from typing import Self

from .handles import DirectoryEntry, FileIdentity
from .input_policy import InputViolation, safe_text


def is_supported() -> bool:
    """Whether this platform can open a child relative to a directory descriptor."""
    return (
        os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.stat in os.supports_follow_symlinks
        and hasattr(os, "O_NOFOLLOW")
    )


class _Descriptor:
    """Owns one file descriptor. ``__del__`` covers owners that are simply dropped."""

    __slots__ = ("_fd",)

    def __init__(self, fd: int) -> None:
        self._fd: int | None = fd

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    def _open_fd(self) -> int:
        if self._fd is None:
            raise InputViolation("unreadable_input", "descriptor is already closed")
        return self._fd


class PosixFile(_Descriptor):
    __slots__ = ()

    def identity(self) -> FileIdentity:
        info = os.fstat(self._open_fd())
        return FileIdentity(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)

    def read_limited(self, limit: int) -> bytes:
        try:
            return os.read(self._open_fd(), limit + 1)
        except OSError as exc:
            raise _violation(exc) from exc


class PosixDirectory(_Descriptor):
    __slots__ = ()

    @classmethod
    def open_root(cls, path: Path) -> Self:
        """Open the root by path. This is the only time a path is resolved."""
        return cls(_open(path, _DIRECTORY_FLAGS))

    def open_child(self, name: str, directory: bool) -> PosixDirectory | PosixFile:
        if directory:
            return PosixDirectory(_open(name, _DIRECTORY_FLAGS, self._open_fd()))
        # O_NONBLOCK: a file swapped for a named pipe must not block the open.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        child = PosixFile(_open(name, flags, self._open_fd()))
        if not stat.S_ISREG(os.fstat(child._open_fd()).st_mode):
            child.close()
            raise InputViolation("unreadable_input", "input is not a regular file")
        return child

    def entries(self) -> tuple[DirectoryEntry, ...]:
        fd = self._open_fd()
        try:
            with os.scandir(fd) as listing:
                names = sorted(entry.name for entry in listing)
            infos = [(name, os.stat(name, dir_fd=fd, follow_symlinks=False)) for name in names]
        except OSError as exc:
            raise _violation(exc) from exc
        return tuple(
            DirectoryEntry(
                name=name,
                is_directory=stat.S_ISDIR(info.st_mode),
                is_reparse_point=stat.S_ISLNK(info.st_mode),
                size=info.st_size,
            )
            for name, info in infos
            # Pipes, sockets and devices are never input.
            if stat.S_IFMT(info.st_mode) in (stat.S_IFDIR, stat.S_IFREG, stat.S_IFLNK)
        )


def _open(path: Path | str, flags: int, parent: int | None = None) -> int:
    try:
        return os.open(path, flags, dir_fd=parent)
    except OSError as exc:
        # Linux reports ENOTDIR, not ELOOP, for a link opened with O_DIRECTORY.
        if exc.errno == errno.ENOTDIR and _is_link(path, parent):
            exc = OSError(errno.ELOOP, os.strerror(errno.ELOOP))
        raise _violation(exc) from exc


def _is_link(path: Path | str, parent: int | None) -> bool:
    try:
        return stat.S_ISLNK(os.stat(path, dir_fd=parent, follow_symlinks=False).st_mode)
    except OSError:
        return False


def _violation(exc: OSError) -> InputViolation:
    if exc.errno == errno.ELOOP:
        return InputViolation("symlink_not_allowed", "symbolic links are not accepted")
    return InputViolation("unreadable_input", safe_text(exc))


_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0)
