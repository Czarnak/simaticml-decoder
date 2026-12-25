"""Project mode from an export folder to an in-memory ``ProjectIndex``.

The steps are: discovery, adapting each file, the ``--library-root`` override, and
reference resolution. Nothing here writes files or uses ``fold``/``emit``.

``--library-root`` is applied after adapting, as a separate step, so that
``project_xml`` only knows the folder convention and explicit user intent wins over it.

Diagnostics from all steps are merged and sorted, so repeated runs give an identical
index.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path, PurePosixPath

from .project_discovery import discover_project_files
from .project_index import index_project_artifacts
from .project_model import (
    ArtifactOrigin,
    DiagnosticCode,
    InputFormat,
    ProjectDiagnostic,
    ProjectIndex,
    ProjectLimits,
    SourceLocation,
)
from .project_xml import ParsedArtifact, parse_simaticml_artifact

_PROJECT_SUFFIXES = {".xml": InputFormat.SIMATICML_XML}

# --------------------------------------------------------------------------- #
# --library-root validation                                                    #
# --------------------------------------------------------------------------- #

# Matches a Windows drive-letter prefix (e.g. ``C:\Lib`` or ``C:/Lib``).
# ``PurePosixPath.is_absolute()`` is False for these under POSIX semantics
# (POSIX has no drive letters), so this must be checked explicitly -- see
# ``_validate_library_roots``'s docstring.
_DRIVE_LETTER_PREFIX = re.compile(r"^[A-Za-z]:")


def _validate_library_roots(
    library_roots: tuple[str, ...],
) -> tuple[tuple[PurePosixPath, ...], tuple[ProjectDiagnostic, ...]]:
    """Normalize and validate every raw ``--library-root`` value.

    A value is rejected -- with an ``OUTSIDE_ROOT`` diagnostic, never a raised
    exception -- when it is:

    - empty (``PurePosixPath('')`` normalizes to ``'.'``, which is
      "relative to" every artifact and would silently reclassify the whole
      project as ``PROJECT_LIBRARY``);
    - a path containing a backslash (Windows-style separators are never
      reinterpreted as POSIX separators here -- doing so silently would
      turn a caller's typo into either an opaque single segment that
      matches nothing, or a different path than intended; rejecting
      outright is clearer than silently guessing);
    - a Windows drive-letter-prefixed path (e.g. ``C:\\Lib``) -- these are
      not ``PurePosixPath.is_absolute()`` under POSIX semantics, so they
      must be checked separately from the absolute-path check below;
    - absolute (POSIX-style, ``PurePosixPath.is_absolute()``); or
    - containing a ``..`` segment.

    Any of these would otherwise let a caller point the override outside
    the project root it nominally applies to, or silently no-op instead of
    matching anything. Valid values are returned as normalized
    ``PurePosixPath``s ready for the ``is_relative_to`` check below.
    """
    valid: list[PurePosixPath] = []
    diagnostics: list[ProjectDiagnostic] = []
    for raw in library_roots:
        candidate = PurePosixPath(raw)
        is_invalid = (
            not raw
            or "\\" in raw
            or _DRIVE_LETTER_PREFIX.match(raw) is not None
            or candidate.is_absolute()
            or ".." in candidate.parts
        )
        if is_invalid:
            diagnostics.append(
                ProjectDiagnostic(
                    code=DiagnosticCode.OUTSIDE_ROOT,
                    severity="error",
                    message=(
                        f"--library-root {raw!r} is not a normalized relative path "
                        "under the project root and was ignored"
                    ),
                    location=SourceLocation(candidate),
                )
            )
            continue
        valid.append(candidate)
    return tuple(valid), tuple(diagnostics)


def _apply_library_root_override(
    artifact: ParsedArtifact, library_roots: tuple[PurePosixPath, ...]
) -> ParsedArtifact:
    """Override ``artifact``'s origin to ``PROJECT_LIBRARY`` when its location
    falls under one of ``library_roots``. A no-op (returns ``artifact``
    unchanged) whenever ``library_roots`` is empty or none match -- this must
    not change behavior for the common case where no ``--library-root`` was
    given.

    Immutable by construction: ``dataclasses.replace`` the identity, then the
    record, then the artifact -- never mutates any of the three in place.
    """
    if not library_roots:
        return artifact

    relative_path = artifact.record.location.relative_path
    if not any(relative_path.is_relative_to(root) for root in library_roots):
        return artifact

    record = artifact.record
    overridden_identity = dataclasses.replace(
        record.identity, origin=ArtifactOrigin.PROJECT_LIBRARY
    )
    overridden_record = dataclasses.replace(record, identity=overridden_identity)
    return dataclasses.replace(artifact, record=overridden_record)


# --------------------------------------------------------------------------- #
# Entry point                                                                  #
# --------------------------------------------------------------------------- #


def index_simaticml_project(
    root: Path, library_roots: tuple[str, ...], limits: ProjectLimits
) -> ProjectIndex:
    """Index a whole V21 SimaticML project export rooted at ``root``.

    Orchestrates, in order: bounded discovery (``.xml`` files only) ->
    per-file V21 adaptation -> the ``--library-root`` origin override ->
    reference resolution. Diagnostics from all three sources (discovery,
    library-root validation, resolution) are merged and sorted into one
    deterministic order before returning -- see module docstring.

    Serial and deterministic by construction: every step here is a plain
    generator expression or comprehension over an already-produced tuple, no
    threads or multiprocessing anywhere in this call chain.
    """
    discovery = discover_project_files(root, _PROJECT_SUFFIXES, limits)
    parsed = tuple(parse_simaticml_artifact(candidate, limits) for candidate in discovery.files)

    validated_roots, root_diagnostics = _validate_library_roots(library_roots)
    overridden = tuple(
        _apply_library_root_override(artifact, validated_roots) for artifact in parsed
    )

    index = index_project_artifacts(overridden, limits)

    merged_diagnostics = discovery.diagnostics + root_diagnostics + index.diagnostics
    sorted_diagnostics = tuple(sorted(merged_diagnostics, key=lambda diagnostic: diagnostic.sort_key))

    return dataclasses.replace(index, diagnostics=sorted_diagnostics)
