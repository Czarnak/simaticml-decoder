"""What the directory search needs from a platform.

``posix_handles`` and ``windows_handles`` each provide these two handle types. A child
is always opened relative to its parent's open handle, never through a path, and a
symbolic link or other reparse point is rejected instead of followed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, Self


@dataclass(frozen=True, slots=True)
class FileIdentity:
    """Tells whether a reopened file is the same, unmodified file.

    ``modified`` is in the platform's own unit; it is only ever compared.
    """

    volume: int
    file_id: int
    size: int
    modified: int


@dataclass(frozen=True, slots=True)
class DirectoryEntry:
    """One child as reported by a directory listing. ``size`` is for files only."""

    name: str
    is_directory: bool
    is_reparse_point: bool = False
    size: int = 0


class FileHandle(Protocol):
    def __enter__(self) -> Self: ...

    def __exit__(self, *exc: object) -> None: ...

    def identity(self) -> FileIdentity: ...

    def read_limited(self, limit: int) -> bytes:
        """Up to ``limit + 1`` bytes, so that the caller can detect a larger file."""
        ...


class DirectoryHandle(Protocol):
    def __enter__(self) -> Self: ...

    def __exit__(self, *exc: object) -> None: ...

    def close(self) -> None: ...

    def entries(self) -> tuple[DirectoryEntry, ...]:
        """Files, folders and links, sorted by name. Links are flagged, not hidden."""
        ...

    def open_child(self, name: str, directory: bool) -> DirectoryHandle | FileHandle: ...
