"""The one directory search, shared by block mode and project mode.

Two things vary, and each is passed in instead of having its own copy of the search:

* the platform, through the handle types described in ``handles``;
* what to do about a link or an exceeded limit, through ``on_problem``. Block mode
  raises there, which ends the search. Project mode records it, and the search goes on.

No file stays open. The search opens each file once to note its identity, and reading
opens it again from the root handle, folder by folder, checking that it is still the
same unmodified file. A swap in between is therefore detected, never followed.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator, Set
from dataclasses import dataclass
from pathlib import Path, PurePath

from .handles import DirectoryEntry, DirectoryHandle, FileHandle, FileIdentity
from .input_policy import (
    DEFAULT_LIMITS,
    InputArtifact,
    InputLimits,
    InputViolation,
    validated_xml_text,
)

SYMLINK = "symlink_not_allowed"
TOO_DEEP = "traversal_too_deep"
TOO_MANY_FILES = "too_many_files"
FILE_TOO_LARGE = "file_too_large"
TREE_TOO_LARGE = "tree_too_large"

ProblemHandler = Callable[[str, PurePath], None]
"""Called with one of the codes above and the root-relative path it concerns."""

_BLOCK_MODE_SUFFIXES = frozenset({".xml", ".s7dcl", ".s7res"})

_BLOCK_MODE_MESSAGES = {
    SYMLINK: "symbolic links are not accepted",
    TOO_DEEP: "input tree exceeds the depth limit",
    TOO_MANY_FILES: "input tree exceeds the file-count limit",
}


def discover_input_files(
    root: Path, recursive: bool, limits: InputLimits = DEFAULT_LIMITS
) -> tuple[InputArtifact, ...]:
    """Every block-mode input under ``root``. Any problem rejects the whole tree.

    SIMATIC SD files are included so that they are reported as unsupported.
    """
    return tuple(
        find_files(root, _BLOCK_MODE_SUFFIXES, limits, _reject_tree, recursive=recursive)
    )


def _reject_tree(code: str, _path: PurePath) -> None:
    raise InputViolation(code, _BLOCK_MODE_MESSAGES[code])


def find_files(
    root: Path,
    suffixes: Set[str],
    limits: InputLimits,
    on_problem: ProblemHandler,
    *,
    recursive: bool = True,
    max_total_bytes: int | None = None,
) -> Iterator[InputArtifact]:
    """Yield matching files in a deterministic order.

    With ``max_total_bytes`` the search also enforces the size limits. Without it, an
    oversized file is found normally and rejected when it is read.
    """
    search = _Search(
        root=_open_root(root),
        suffixes=suffixes,
        limits=limits,
        on_problem=on_problem,
        recursive=recursive,
        max_total_bytes=max_total_bytes,
    )
    try:
        yield from search.walk(search.root, PurePath(), depth=0)
    except _SearchStopped:
        return


def _open_root(root: Path) -> DirectoryHandle:
    if sys.platform == "win32":
        from .windows_handles import NativeDirectory

        return NativeDirectory.open_root(root)

    from . import posix_handles

    if not posix_handles.is_supported():
        raise InputViolation(
            "unsupported_platform",
            "directory discovery requires descriptor-relative filesystem support",
        )
    return posix_handles.PosixDirectory.open_root(root)


class _SearchStopped(Exception):
    """A limit for the whole tree was reached and ``on_problem`` did not raise."""


@dataclass
class _Search:
    root: DirectoryHandle
    suffixes: Set[str]
    limits: InputLimits
    on_problem: ProblemHandler
    recursive: bool
    max_total_bytes: int | None
    file_count: int = 0
    total_bytes: int = 0

    def walk(
        self, directory: DirectoryHandle, prefix: PurePath, depth: int
    ) -> Iterator[InputArtifact]:
        entries = directory.entries()
        declared = {
            PurePath(entry.name).stem
            for entry in entries
            if not entry.is_directory and PurePath(entry.name).suffix.lower() == ".s7dcl"
        }
        for entry in entries:
            path = prefix / entry.name
            if entry.is_reparse_point:
                self.on_problem(SYMLINK, path)
            elif entry.is_directory:
                if self.recursive:
                    yield from self._enter(directory, path, depth + 1)
            elif path.suffix.lower() in self.suffixes and self._fits(entry, path):
                artifact = self._artifact(directory, entry, path, path.stem in declared)
                if artifact is not None:
                    yield artifact

    def _enter(
        self, parent: DirectoryHandle, path: PurePath, depth: int
    ) -> Iterator[InputArtifact]:
        if depth > self.limits.max_depth:
            self.on_problem(TOO_DEEP, path)
            return
        child = self._open(parent, path, directory=True)
        if child is not None:
            with child:
                yield from self.walk(child, path, depth)

    def _fits(self, entry: DirectoryEntry, path: PurePath) -> bool:
        if self.file_count >= self.limits.max_files:
            self._stop(TOO_MANY_FILES, path)
        if self.max_total_bytes is not None:
            if entry.size > self.limits.max_file_bytes:
                self.on_problem(FILE_TOO_LARGE, path)
                return False
            if self.total_bytes + entry.size > self.max_total_bytes:
                self._stop(TREE_TOO_LARGE, path)
        return True

    def _stop(self, code: str, path: PurePath) -> None:
        self.on_problem(code, path)
        raise _SearchStopped

    def _artifact(
        self, directory: DirectoryHandle, entry: DirectoryEntry, path: PurePath, declared: bool
    ) -> InputArtifact | None:
        handle = self._open(directory, path, directory=False)
        if handle is None:
            return None
        with handle:
            identity = handle.identity()
        self.file_count += 1
        self.total_bytes += entry.size
        suffix = path.suffix.lower()
        return InputArtifact(
            relative_path=path,
            suffix=suffix,
            _reader=_Reader(self.root, path, identity),
            has_declaration=suffix == ".s7res" and declared,
            size=entry.size,
        )

    def _open(
        self, parent: DirectoryHandle, path: PurePath, *, directory: bool
    ) -> DirectoryHandle | FileHandle | None:
        """Open a child, or report that it became a link since it was listed."""
        try:
            return parent.open_child(path.name, directory=directory)
        except InputViolation as exc:
            if exc.code != SYMLINK:
                raise
        self.on_problem(SYMLINK, path)
        return None


@dataclass(frozen=True)
class _Reader:
    """Reads one found file. Keeps the root handle alive while artifacts exist."""

    root: DirectoryHandle
    path: PurePath
    identity: FileIdentity

    def __call__(self, limits: InputLimits) -> bytes:
        with self._reopen() as handle:
            if handle.identity() != self.identity:
                raise InputViolation("input_changed", "file changed after it was found")
            raw = handle.read_limited(limits.max_file_bytes)
        return validated_xml_text(raw, limits).encode("utf-8")

    def _reopen(self) -> FileHandle:
        *folders, name = self.path.parts
        directory = self.root
        try:
            for folder in folders:
                child = directory.open_child(folder, directory=True)
                if directory is not self.root:
                    directory.close()
                directory = child
            return directory.open_child(name, directory=False)
        finally:
            if directory is not self.root:
                directory.close()
