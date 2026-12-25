"""Project-mode discovery: the shared search, with problems recorded as diagnostics."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath

from . import discovery, input_policy
from .project_model import (
    DiagnosticCode,
    InputFormat,
    ProjectDiagnostic,
    ProjectLimits,
    SourceLocation,
)

# Search problem -> (diagnostic code, severity, message).
_PROBLEMS = {
    discovery.SYMLINK: (
        DiagnosticCode.SYMLINK_SKIPPED,
        "warning",
        "symbolic links and other reparse points are not followed",
    ),
    discovery.TOO_DEEP: (
        DiagnosticCode.DEPTH_LIMIT,
        "warning",
        "directory exceeds the configured relative depth limit and was not entered",
    ),
    discovery.FILE_TOO_LARGE: (
        DiagnosticCode.FILE_SIZE_LIMIT,
        "warning",
        "file exceeds the configured per-file byte limit and was skipped",
    ),
    discovery.TOO_MANY_FILES: (
        DiagnosticCode.FILE_COUNT_LIMIT,
        "error",
        "project tree exceeds the configured file-count limit; "
        "remaining files were not discovered",
    ),
    discovery.TREE_TOO_LARGE: (
        DiagnosticCode.TOTAL_SIZE_LIMIT,
        "error",
        "project tree exceeds the configured total-byte budget; "
        "remaining files were not discovered",
    ),
}


@dataclass(frozen=True)
class DiscoveredFile:
    """One project-mode input file. ``size`` was observed during the search."""

    artifact: input_policy.InputArtifact
    location: SourceLocation
    input_format: InputFormat
    size: int


@dataclass(frozen=True)
class DiscoveryResult:
    """The full outcome of one project-mode discovery pass."""

    files: tuple[DiscoveredFile, ...] = ()
    diagnostics: tuple[ProjectDiagnostic, ...] = ()


def discover_project_files(
    root: Path, suffixes: Mapping[str, InputFormat], limits: ProjectLimits
) -> DiscoveryResult:
    """Find project-mode input under ``root``. Never raises for bad input.

    ``suffixes`` maps a file suffix, in any case, to its format. A failure that ends the
    search early is reported as ``DISCOVERY_FAILED``, and the files found so far are kept.
    """
    formats = {suffix.lower(): input_format for suffix, input_format in suffixes.items()}
    files: list[DiscoveredFile] = []
    diagnostics: list[ProjectDiagnostic] = []

    def record(problem: str, path: PurePath) -> None:
        code, severity, message = _PROBLEMS[problem]
        diagnostics.append(ProjectDiagnostic(code, severity, message, _location(path)))

    found = discovery.find_files(
        root,
        formats.keys(),
        input_policy.InputLimits(
            max_file_bytes=limits.max_file_bytes,
            max_files=limits.max_files,
            max_depth=limits.max_relative_depth,
        ),
        record,
        max_total_bytes=limits.max_total_bytes,
    )
    try:
        for artifact in found:
            files.append(
                DiscoveredFile(
                    artifact=artifact,
                    location=_location(artifact.relative_path),
                    input_format=formats[artifact.suffix],
                    size=artifact.size,
                )
            )
    except input_policy.InputViolation as exc:
        message = input_policy.safe_text(f"{exc.code}: {exc.message}")
        diagnostics.append(
            ProjectDiagnostic(
                DiagnosticCode.DISCOVERY_FAILED, "error", message, _location(PurePath())
            )
        )
    return DiscoveryResult(files=tuple(files), diagnostics=tuple(diagnostics))


def _location(path: PurePath) -> SourceLocation:
    return SourceLocation(PurePosixPath(path.as_posix()))
