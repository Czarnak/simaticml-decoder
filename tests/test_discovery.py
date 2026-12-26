"""Tests for the directory search shared by block mode and project mode.

Three groups: the search rules against an in-memory tree (every platform), the real
filesystem through whichever adapter this host uses, and reading a file after the
search has finished.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path, PurePath

import pytest

from simaticml_decoder import cli, discovery
from simaticml_decoder.discovery import discover_input_files
from simaticml_decoder.handles import DirectoryEntry, FileIdentity
from simaticml_decoder.input_policy import InputLimits, InputViolation
from simaticml_decoder.project import index_simaticml_project
from simaticml_decoder.project_discovery import discover_project_files
from simaticml_decoder.project_model import DiagnosticCode, InputFormat, ProjectLimits

_XML = b"<Document/>"
_UDT = (
    Path(__file__).parent / "fixtures" / "SimaticML" / "Types" / "UDTs" / "UDT_Device.xml"
).read_bytes()


# --- search rules, against an in-memory tree ----------------------------------


class _FakeFile:
    def __init__(self, size: int = 10, *, swapped: bool = False, broken: bool = False) -> None:
        self.size = size
        self.swapped = swapped  # listed as a file, but a link by the time it is opened
        self.broken = broken

    def __enter__(self):
        return self

    def __exit__(self, *_exc: object) -> None:
        pass

    def identity(self) -> FileIdentity:
        return FileIdentity(volume=1, file_id=id(self), size=self.size, modified=0)


class _FakeDirectory:
    """``children`` maps names to files, directories, or ``None`` for a link."""

    def __init__(self, children: dict, *, swapped: bool = False, broken: bool = False) -> None:
        self.children = children
        self.swapped = swapped
        self.broken = broken

    def __enter__(self):
        return self

    def __exit__(self, *_exc: object) -> None:
        pass

    def entries(self) -> tuple[DirectoryEntry, ...]:
        return tuple(
            DirectoryEntry(
                name=name,
                is_directory=isinstance(child, _FakeDirectory),
                is_reparse_point=child is None,
                size=getattr(child, "size", 0),
            )
            for name, child in sorted(self.children.items())
        )

    def open_child(self, name: str, directory: bool):
        child = self.children[name]
        assert child is not None, "a listed link must never be opened"
        assert isinstance(child, _FakeDirectory) is directory
        if child.swapped:
            raise InputViolation("symlink_not_allowed", "symbolic links are not accepted")
        if child.broken:
            raise InputViolation("unreadable_input", "boom")
        return child


@pytest.fixture
def tree(monkeypatch):
    """Make the search see an in-memory tree instead of the filesystem."""

    def use(children: dict) -> Path:
        monkeypatch.setattr(discovery, "_open_root", lambda _root: _FakeDirectory(children))
        return Path("root")

    return use


def _block_mode(root: Path, *, recursive: bool = True, **limits: int) -> list[str]:
    found = discover_input_files(root, recursive, InputLimits(**limits))
    return [artifact.relative_path.as_posix() for artifact in found]


def _project_mode(root: Path, **limits: int) -> tuple[list[str], list[tuple[str, str]]]:
    result = discover_project_files(
        root, {".xml": InputFormat.SIMATICML_XML}, ProjectLimits(**limits)
    )
    return (
        [item.location.relative_path.as_posix() for item in result.files],
        [(d.code.value, d.location.relative_path.as_posix()) for d in result.diagnostics],
    )


def test_files_are_found_in_name_order(tree):
    root = tree(
        {"b.xml": _FakeFile(), "a": _FakeDirectory({"C.XML": _FakeFile()}), "x.txt": _FakeFile()}
    )

    assert _block_mode(root) == ["a/C.XML", "b.xml"]
    assert _project_mode(root) == (["a/C.XML", "b.xml"], [])


def test_subfolders_are_skipped_when_not_recursive(tree):
    root = tree({"sub": _FakeDirectory({"nested.xml": _FakeFile()}), "top.xml": _FakeFile()})

    assert _block_mode(root, recursive=False) == ["top.xml"]


def test_only_block_mode_finds_simatic_sd_files(tree):
    root = tree(
        {"orphan.s7res": _FakeFile(), "pair.s7dcl": _FakeFile(), "pair.s7res": _FakeFile()}
    )

    declared = {a.relative_path.name: a.has_declaration for a in discover_input_files(root, True)}

    assert declared == {"orphan.s7res": False, "pair.s7dcl": False, "pair.s7res": True}
    assert _project_mode(root) == ([], [])


# One row per problem: the tree, the limits, what block mode raises, what project mode
# finds, and what it reports. Block mode checks sizes only when it reads a file.
_KEPT = {"z.xml": _FakeFile()}
_PROBLEM_CASES = {
    "link": (
        {"link.xml": None, **_KEPT},
        {},
        "symlink_not_allowed",
        ["z.xml"],
        [("symlink_skipped", "link.xml")],
    ),
    "file swapped for a link": (
        {"race.xml": _FakeFile(swapped=True), **_KEPT},
        {},
        "symlink_not_allowed",
        ["z.xml"],
        [("symlink_skipped", "race.xml")],
    ),
    "folder swapped for a link": (
        {"race": _FakeDirectory({}, swapped=True), **_KEPT},
        {},
        "symlink_not_allowed",
        ["z.xml"],
        [("symlink_skipped", "race")],
    ),
    "too deep": (
        {"a": _FakeDirectory({"b": _FakeDirectory({"deep.xml": _FakeFile()})}), **_KEPT},
        {"depth": 1},
        "traversal_too_deep",
        ["z.xml"],
        [("depth_limit", "a/b")],
    ),
    "too many files, reached in a subfolder": (
        {"a": _FakeDirectory({"x.xml": _FakeFile(), "y.xml": _FakeFile()}), **_KEPT},
        {"files": 1},
        "too_many_files",
        ["a/x.xml"],
        [("file_count_limit", "a/y.xml")],
    ),
    "unreadable file": (
        {"a.xml": _FakeFile(), "b.xml": _FakeFile(broken=True), **_KEPT},
        {},
        "unreadable_input",
        ["a.xml"],
        [("discovery_failed", ".")],
    ),
    "unreadable folder": (
        {"a.xml": _FakeFile(), "b": _FakeDirectory({}, broken=True), **_KEPT},
        {},
        "unreadable_input",
        ["a.xml"],
        [("discovery_failed", ".")],
    ),
}


@pytest.mark.parametrize(
    ("children", "limits", "violation", "found", "reported"),
    _PROBLEM_CASES.values(),
    ids=_PROBLEM_CASES.keys(),
)
def test_block_mode_rejects_the_tree_and_project_mode_reports(
    tree, children, limits, violation, found, reported
):
    root = tree(children)
    depth, files = limits.get("depth", 32), limits.get("files", 100)

    with pytest.raises(InputViolation, match=violation):
        _block_mode(root, max_depth=depth, max_files=files)
    assert _project_mode(root, max_relative_depth=depth, max_files=files) == (found, reported)


def test_project_mode_skips_an_oversized_file(tree):
    root = tree({"big.xml": _FakeFile(64), "small.xml": _FakeFile(10)})

    assert _project_mode(root, max_file_bytes=16) == (
        ["small.xml"],
        [("file_size_limit", "big.xml")],
    )


def test_project_mode_stops_at_the_total_size_limit(tree):
    root = tree({"a.xml": _FakeFile(10), "b.xml": _FakeFile(10), "c.xml": _FakeFile(1)})

    assert _project_mode(root, max_total_bytes=15) == (
        ["a.xml"],
        [("total_size_limit", "b.xml")],
    )


# --- the real filesystem -------------------------------------------------------


def _link_directory(link: Path, target: Path) -> None:
    if sys.platform == "win32":  # a junction needs no special privilege
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def test_paths_are_relative_to_the_root(tmp_path):
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "block.xml").write_bytes(_XML)

    (artifact,) = discover_input_files(tmp_path, recursive=True)

    assert artifact.relative_path == PurePath("nested") / "block.xml"


def test_block_mode_rejects_a_linked_file(tmp_path):
    (tmp_path / "target.xml").write_bytes(_XML)
    try:
        (tmp_path / "linked.xml").symlink_to(tmp_path / "target.xml")
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")

    with pytest.raises(InputViolation, match="symlink_not_allowed"):
        discover_input_files(tmp_path, recursive=True)


def test_block_mode_rejects_a_linked_folder(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    _link_directory(root / "linked", outside)

    with pytest.raises(InputViolation, match="symlink_not_allowed"):
        discover_input_files(root, recursive=True)


# --- reading after the search ---------------------------------------------------

@pytest.fixture
def few_open_files():
    """Lower this process's open-file limit to just above what is open now."""
    resource = pytest.importorskip("resource")
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    in_use = max(int(name) for name in os.listdir("/dev/fd"))
    resource.setrlimit(resource.RLIMIT_NOFILE, (in_use + 20, hard))
    yield 20
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def _many_files(root: Path, count: int) -> None:
    for index in range(count):
        folder = root / f"group_{index % 3}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"udt_{index:03}.xml").write_bytes(_UDT)


def test_block_mode_reads_more_files_than_may_be_open(tmp_path, few_open_files):
    _many_files(tmp_path, few_open_files * 3)

    artifacts = discover_input_files(tmp_path, recursive=True)

    assert len(artifacts) == few_open_files * 3
    assert all(artifact.read_bytes(InputLimits()) for artifact in artifacts)


def test_project_mode_reads_more_files_than_may_be_open(tmp_path, few_open_files):
    _many_files(tmp_path, few_open_files * 3)

    index = index_simaticml_project(tmp_path, (), ProjectLimits())

    assert len(index.artifacts) == few_open_files * 3
    assert DiagnosticCode.DISCOVERY_FAILED not in [d.code for d in index.diagnostics]


def _found_in_subfolder(root: Path):
    (root / "sub").mkdir(parents=True)
    source = root / "sub" / "block.xml"
    source.write_bytes(_XML)
    (artifact,) = discover_input_files(root, recursive=True)
    return source, artifact


def test_an_unchanged_file_is_read_after_the_search(tmp_path):
    _source, artifact = _found_in_subfolder(tmp_path)

    assert artifact.read_bytes(InputLimits()) == _XML


def test_a_file_replaced_after_the_search_is_rejected(tmp_path):
    source, artifact = _found_in_subfolder(tmp_path / "root")
    other = tmp_path / "other.xml"
    other.write_bytes(_XML)  # same size and content, but a different file
    os.replace(other, source)

    with pytest.raises(InputViolation, match="input_changed"):
        artifact.read_bytes(InputLimits())


def test_a_file_edited_after_the_search_is_rejected(tmp_path):
    source, artifact = _found_in_subfolder(tmp_path)
    source.write_bytes(b"<Document></Document>")

    with pytest.raises(InputViolation, match="input_changed"):
        artifact.read_bytes(InputLimits())


def test_a_file_deleted_after_the_search_is_rejected(tmp_path):
    source, artifact = _found_in_subfolder(tmp_path)
    source.unlink()

    with pytest.raises(InputViolation, match="unreadable_input"):
        artifact.read_bytes(InputLimits())


def test_a_folder_swapped_for_a_link_after_the_search_is_not_followed(tmp_path):
    root = tmp_path / "root"
    source, artifact = _found_in_subfolder(root)
    moved = tmp_path / "moved"
    os.replace(source.parent, moved)  # the very same file, now outside the root
    _link_directory(root / "sub", moved)

    with pytest.raises(InputViolation, match="symlink_not_allowed"):
        artifact.read_bytes(InputLimits())


def test_a_changed_file_does_not_stop_the_batch(tmp_path, monkeypatch, capsys):
    fixture = Path(__file__).parent / "fixtures/SimaticML/PLC_1/Program blocks/Main.xml"
    for name in ("a.xml", "b.xml"):
        (tmp_path / name).write_bytes(fixture.read_bytes())
    search = cli.discover

    def search_then_edit(root, recursive):
        found = search(root, recursive)
        (tmp_path / "a.xml").write_bytes(_XML)
        return found

    monkeypatch.setattr(cli, "discover", search_then_edit)

    assert cli.main([str(tmp_path), "-o", str(tmp_path / "out")]) == 1
    assert "1 decoded, 1 failed" in capsys.readouterr().err
