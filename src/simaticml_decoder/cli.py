"""Command-line entry point: one block or a whole directory in, SCL and/or JSON out.

Surface:

    simaticml-decode PATH [-o OUTDIR] [--format {scl,json,both}] [--no-recursive] [-q]
    simaticml-decode --project ROOT [-o OUTDIR] [--library-root RELATIVE_PATH]... [-q]

``PATH`` is either a single exported SimaticML ``.xml`` block (decoded as before) or
a **directory**. For a directory the tool discovers every ``.xml`` block beneath it
and decodes each through the same pipeline; the output tree **mirrors** the input's
internal folder structure (``blocks/motion/Axis.xml`` -> ``OUTDIR/motion/Axis.scl``).

The pipeline is the three phases in order:

    parse.parse_file  XML       -> model.Document
    fold.fold_block   model.*   -> ir.DecodedBlock
    emit.emit_scl / emit.emit_sidecar         -> .scl text + .json sidecar

Artifacts are written as ``<stem>.scl`` and ``<stem>.json`` either next to the input
(no ``-o``) or under ``--output`` (with the relative subtree preserved). Warnings
(deferred constructs, unknown instructions) are reported on stderr but do not fail
the run. In directory mode one bad file is reported without aborting the batch, and
PLC data types and tag tables are listed as skipped, because they hold no logic.

Exit code 0 means that everything that should be processed was processed. It is 1 when
a file failed, the input does not exist, or a project index is incomplete, and 2 for
wrong arguments.

``--project ROOT`` is a separate, explicit mode: it indexes a whole V21 project
export (``project.index_simaticml_project``) instead of decoding blocks, and always
writes a single ``project-manifest.json`` analysis artifact -- never ``.scl``/
``.json`` sidecars. Exactly one of ``PATH`` or ``--project`` must be given; the two
modes are mutually exclusive and never combined in one invocation.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path, PurePath
from xml.etree import ElementTree as ET

from . import __version__, emit, fold, ir, model, parse
from .discovery import discover_input_files
from .input_policy import (
    DEFAULT_LIMITS,
    InputArtifact,
    InputViolation,
    read_xml,
    safe_text,
    validate_artifact_format,
)
from .project import index_simaticml_project
from .project_emit import write_project_manifest
from .project_model import INCOMPLETE_CODES, ArtifactStatus, ProjectLimits

_EPILOG = """\
examples:
  simaticml-decode Motor.xml                 # writes Motor.scl + Motor.json beside it
  simaticml-decode Motor.xml -o out/         # writes into out/
  simaticml-decode Motor.xml --format scl    # SCL only
  simaticml-decode blocks/ -o decoded/       # bulk: mirror blocks/'s subtree into decoded/
  simaticml-decode blocks/ --no-recursive    # only the top level of blocks/
  simaticml-decode --project MyProject/      # index a V21 project export
  simaticml-decode --project MyProject/ -o out/ --library-root "PLC_1/Libraries"
"""


@dataclass(frozen=True)
class FileOutcome:
    """Result of decoding one file. Carries enough to report without re-deriving."""

    source: PurePath
    status: str  # "ok" | "skipped" | "error"
    decoded: ir.DecodedBlock | None = None
    written: tuple[Path, ...] = ()
    error: str | None = None
    skip_reason: str | None = None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="simaticml-decode",
        description="Translate an exported SimaticML LAD/FBD block (TIA V21) into "
        "readability-first SCL plus a JSON metadata sidecar. Point at a single .xml "
        "file or at a directory to decode every block beneath it.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "input",
        metavar="PATH",
        nargs="?",
        default=None,
        help="a SimaticML .xml block, or a directory to decode in bulk "
        "(its subtree is mirrored into --output). Omit when using --project.",
    )
    p.add_argument(
        "-o",
        "--output",
        metavar="DIR",
        help="output directory (default: alongside each input file, or the "
        "project root itself in --project mode). In directory mode the "
        "input's relative subtree is preserved here.",
    )
    p.add_argument(
        "--format",
        choices=("scl", "json", "both"),
        default="both",
        help="which artifact(s) to write (default: both)",
    )
    p.add_argument(
        "--no-recursive",
        dest="recursive",
        action="store_false",
        help="in directory mode, decode only the top level (no subdirectories)",
    )
    p.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="suppress the per-file progress/warning summary on stderr",
    )
    p.add_argument(
        "--project",
        metavar="ROOT",
        default=None,
        help="index a whole V21 project export instead of decoding a block; "
        "writes ROOT/project-manifest.json (or OUTDIR/project-manifest.json "
        "with -o). Mutually exclusive with PATH.",
    )
    p.add_argument(
        "--library-root",
        action="append",
        default=[],
        metavar="RELATIVE_PATH",
        help="project-relative path (repeatable) to force as "
        "ArtifactOrigin.PROJECT_LIBRARY, overriding the Types/ vs PLC_1/ "
        "path convention; must be a normalized relative path under --project",
    )
    p.add_argument(
        "--max-files",
        type=int,
        default=ProjectLimits().max_files,
        help="--project mode: maximum number of files to discover (default: %(default)s)",
    )
    p.add_argument(
        "--max-file-bytes",
        type=int,
        default=ProjectLimits().max_file_bytes,
        help="--project mode: maximum size of any one file, in bytes (default: %(default)s)",
    )
    p.add_argument(
        "--max-total-bytes",
        type=int,
        default=ProjectLimits().max_total_bytes,
        help="--project mode: maximum combined size of all discovered files, in bytes "
        "(default: %(default)s)",
    )
    p.add_argument(
        "--max-depth",
        type=int,
        default=ProjectLimits().max_relative_depth,
        help="--project mode: maximum directory nesting depth under ROOT (default: %(default)s)",
    )
    p.add_argument(
        "--max-xml-elements",
        type=int,
        default=ProjectLimits().max_xml_elements,
        help="--project mode: maximum XML element count per artifact (default: %(default)s)",
    )
    p.add_argument(
        "--max-xml-depth",
        type=int,
        default=ProjectLimits().max_xml_depth,
        help="--project mode: maximum XML nesting depth per artifact (default: %(default)s)",
    )
    p.add_argument(
        "--max-reference-edges",
        type=int,
        default=ProjectLimits().max_reference_edges,
        help="--project mode: maximum resolved reference edges (default: %(default)s)",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    has_input = args.input is not None
    has_project = args.project is not None
    if has_input == has_project:
        given = "both PATH and --project" if has_input else "neither PATH nor --project"
        print(f"error: pass exactly one of PATH or --project (got {given})", file=sys.stderr)
        return 2

    if has_project:
        return _main_project(args)

    input_path = Path(args.input)
    fmt = args.format

    if input_path.is_file():
        out_dir = Path(args.output) if args.output else input_path.parent
        outcomes = [decode_file(input_path, out_dir, fmt)]
        _report(outcomes, input_root=None, quiet=args.quiet)
        return _exit_code(outcomes)

    if input_path.is_dir():
        out_root = Path(args.output) if args.output else input_path
        try:
            artifacts = discover(input_path, recursive=args.recursive)
        except InputViolation as exc:
            print(f"error: {_input_error(input_path, exc)}", file=sys.stderr)
            return 1
        if not artifacts:
            print(f"no .xml blocks found under {input_path}", file=sys.stderr)
            return 0
        outcomes = [
            decode_artifact(artifact, _dest_dir(artifact.relative_path, out_root), fmt)
            for artifact in artifacts
        ]
        _report(outcomes, input_root=input_path, quiet=args.quiet)
        return _exit_code(outcomes)

    print(f"error: no input to decode: {input_path} not found", file=sys.stderr)
    return 1


def _main_project(args: argparse.Namespace) -> int:
    """``--project`` mode: index a whole V21 project export and write a single
    ``project-manifest.json``. Never calls ``fold.fold_block()`` or
    ``emit.emit_scl()``/``emit.emit_sidecar()`` -- project mode's only output
    is the analysis-only, non-re-importable manifest.

    ``write_project_manifest`` deliberately propagates ``OSError`` (its own
    docstring scopes CLI-layer error translation out of that module) -- this
    is the translation point: a write failure (read-only ``-o``, permission
    denied, disk full, ...) is reported as a clean ``OUTPUT_FAILED`` CLI
    error with a nonzero exit, the same convention ``_finish_decode`` already
    uses for legacy-mode output failures, instead of an uncaught traceback.
    """
    project_root = Path(args.project)
    if not project_root.is_dir():
        # Checked first, because writing the manifest would create the folder.
        print(f"error: project folder {project_root} not found", file=sys.stderr)
        return 1
    limits = ProjectLimits(
        max_files=args.max_files,
        max_file_bytes=args.max_file_bytes,
        max_total_bytes=args.max_total_bytes,
        max_relative_depth=args.max_depth,
        max_xml_elements=args.max_xml_elements,
        max_xml_depth=args.max_xml_depth,
        max_reference_edges=args.max_reference_edges,
    )
    index = index_simaticml_project(project_root, tuple(args.library_root), limits)

    out_dir = Path(args.output) if args.output else project_root
    manifest_target = out_dir / "project-manifest.json"
    try:
        manifest_path = write_project_manifest(index, manifest_target)
    except OSError as exc:
        print(f"error: {_error(manifest_target, 'OUTPUT_FAILED', safe_text(exc))}", file=sys.stderr)
        return 1

    if not args.quiet:
        failed = sum(1 for record in index.artifacts if record.status == ArtifactStatus.FAILED)
        print(
            f"{len(index.artifacts)} artifact(s) indexed ({failed} failed), "
            f"{len(index.edges)} reference edge(s), {len(index.diagnostics)} "
            f"diagnostic(s) -> {manifest_path}",
            file=sys.stderr,
        )

    incomplete = [d for d in index.diagnostics if d.code in INCOMPLETE_CODES]
    for diagnostic in incomplete:
        detail = f"{diagnostic.code.value}: {safe_text(diagnostic.message)}"
        print(f"error: INCOMPLETE_INDEX: {detail}", file=sys.stderr)

    failed_any = any(record.status == ArtifactStatus.FAILED for record in index.artifacts)
    return 1 if failed_any or incomplete else 0


def decode_file(source: Path, out_dir: Path, fmt: str) -> FileOutcome:
    """Decode one direct-path block (single-file CLI mode). Kept path-based
    and unchanged in behavior: format validation and reading go through
    ``read_xml``'s live-filesystem checks, exactly as before. Catches its own
    expected errors and reports them through the return value rather than
    aborting — so a batch can continue past a bad file."""
    try:
        doc = parse.parse_document(read_xml(source))
    except InputViolation as exc:
        return FileOutcome(source, "error", error=_input_error(source, exc))
    except ET.ParseError as exc:
        return FileOutcome(source, "error", error=_error(source, "MALFORMED_XML", safe_text(exc)))
    except (OSError, ValueError) as exc:
        return FileOutcome(source, "error", error=_error(source, "INPUT_REJECTED", safe_text(exc)))

    return _finish_decode(source, doc, out_dir, fmt)


def decode_artifact(source: InputArtifact, out_dir: Path, fmt: str) -> FileOutcome:
    """Decode one discovered artifact (directory-mode CLI). The artifact's reader opens
    the file relative to the root handle and rejects it if it changed since the search."""
    try:
        validate_artifact_format(source)
        text = source.read_bytes(DEFAULT_LIMITS).decode("utf-8")
        doc = parse.parse_document(text)
    except InputViolation as exc:
        return FileOutcome(
            source.relative_path, "error", error=_input_error(source.relative_path, exc)
        )
    except ET.ParseError as exc:
        return FileOutcome(
            source.relative_path,
            "error",
            error=_error(source.relative_path, "MALFORMED_XML", safe_text(exc)),
        )
    except parse.NotABlockError as exc:
        if exc.content is not None:
            return FileOutcome(source.relative_path, "skipped", skip_reason=str(exc))
        return FileOutcome(
            source.relative_path,
            "error",
            error=_error(source.relative_path, "INPUT_REJECTED", str(exc)),
        )
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return FileOutcome(
            source.relative_path,
            "error",
            error=_error(source.relative_path, "INPUT_REJECTED", safe_text(exc)),
        )

    return _finish_decode(source.relative_path, doc, out_dir, fmt)


def _finish_decode(source: PurePath, doc: model.Document, out_dir: Path, fmt: str) -> FileOutcome:
    """Shared fold/emit tail for both ``decode_file`` and ``decode_artifact``."""
    try:
        decoded = fold.fold_block(doc)
    except Exception as exc:  # one block must not stop the batch, whatever is wrong with it
        cause = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        return FileOutcome(
            source, "error", error=_error(source, "DECODE_FAILED", f"unable to fold input ({cause})")
        )

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return FileOutcome(source, "error", error=_error(source, "OUTPUT_FAILED", safe_text(exc)))

    stem = source.stem
    written: list[Path] = []
    try:
        if fmt in ("scl", "both"):
            written.append(_write(out_dir / f"{stem}.scl", emit.emit_scl(decoded)))
        if fmt in ("json", "both"):
            sidecar = json.dumps(emit.emit_sidecar(decoded), indent=2, ensure_ascii=False)
            written.append(_write(out_dir / f"{stem}.json", sidecar + "\n"))
    except (OSError, ValueError) as exc:
        return FileOutcome(source, "error", error=_error(source, "OUTPUT_FAILED", safe_text(exc)))

    return FileOutcome(source, "ok", decoded=decoded, written=tuple(written))


def discover(root: Path, recursive: bool) -> tuple[InputArtifact, ...]:
    """Every supported input under ``root``, sorted for deterministic processing."""
    return discover_input_files(root, recursive)


def _dest_dir(relative_path: PurePath, out_root: Path) -> Path:
    """Rebuild the artifact's parent directory under ``out_root`` — this is
    what mirrors the input's internal structure. ``relative_path`` (an
    ``InputArtifact.relative_path``) is already root-relative, so no further
    resolution against the input root is needed."""
    return out_root / relative_path.parent


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _exit_code(outcomes: list[FileOutcome]) -> int:
    return 1 if any(o.status == "error" for o in outcomes) else 0


def _report(outcomes: list[FileOutcome], input_root: Path | None, quiet: bool) -> None:
    """Per-file lines (suppressed by ``-q``), error lines (always shown), and a batch
    summary (shown unless ``-q`` on a batch without failures)."""
    failures = sum(outcome.status == "error" for outcome in outcomes)
    skipped = sum(outcome.status == "skipped" for outcome in outcomes)
    for outcome in outcomes:
        if outcome.status == "error":
            print(f"error: {outcome.error}", file=sys.stderr)
        elif outcome.status == "skipped":
            if not quiet:
                print(
                    f"skipped: {safe_text(outcome.source)}: {outcome.skip_reason}",
                    file=sys.stderr,
                )
        elif not quiet:
            _report_ok(outcome, input_root)

    if input_root is not None and (not quiet or failures):
        ok = len(outcomes) - failures - skipped
        skipped_note = f"{skipped} skipped (not blocks), " if skipped else ""
        print(f"{ok} decoded, {skipped_note}{failures} failed", file=sys.stderr)


def _report_ok(outcome: FileOutcome, input_root: Path | None) -> None:
    """``outcome.source`` is already root-relative in directory mode (it's an
    ``InputArtifact.relative_path``), so the prefix needs no further
    ``.relative_to()`` resolution against ``input_root`` — that parameter is
    only used here as the "are we in directory mode" flag."""
    decoded = outcome.decoded
    prefix = f"{safe_text(outcome.source)}: " if input_root is not None else ""
    label = f"{safe_text(decoded.name)} ({decoded.kind})"
    files = ", ".join(safe_text(p.name) for p in outcome.written)
    print(
        f"{prefix}decoded {label}: {len(decoded.networks)} network(s) -> {files}", file=sys.stderr
    )
    if decoded.warnings:
        print(f"  {len(decoded.warnings)} warning(s):", file=sys.stderr)
        for warning in decoded.warnings:
            print(f"    - {safe_text(warning)}", file=sys.stderr)


def _input_error(source: PurePath, exc: InputViolation) -> str:
    code = exc.code if exc.code == "SD_RESOURCE_WITHOUT_DCL" else "INPUT_REJECTED"
    return _error(source, code, exc.message)


def _error(source: PurePath, code: str, detail: str) -> str:
    return f"{code}: {safe_text(source.name)}: {safe_text(detail)}"


if __name__ == "__main__":
    sys.exit(main())
