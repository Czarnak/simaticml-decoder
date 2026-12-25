"""POSIX descriptor traversal tests, the counterpart of ``test_windows_handles``."""

from __future__ import annotations

import os
import sys

import pytest

from simaticml_decoder import cli, posix_handles
from simaticml_decoder.discovery import discover_input_files
from simaticml_decoder.input_policy import InputViolation

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX descriptors")


def test_entries_are_sorted_and_flag_links(tmp_path):
    (tmp_path / "b.xml").write_bytes(b"bb")
    (tmp_path / "a_dir").mkdir()
    (tmp_path / "c_link").symlink_to(tmp_path / "a_dir")
    os.mkfifo(tmp_path / "d_pipe.xml")

    with posix_handles.PosixDirectory.open_root(tmp_path) as root:
        found = [(e.name, e.is_directory, e.is_reparse_point) for e in root.entries()]

    assert found == [("a_dir", True, False), ("b.xml", False, False), ("c_link", False, True)]


@pytest.mark.parametrize("directory", [False, True])
def test_a_child_swapped_for_a_link_after_the_listing_is_rejected(tmp_path, directory):
    root_path, outside = tmp_path / "root", tmp_path / "outside"
    root_path.mkdir()
    for path in (root_path / "child", outside):
        path.mkdir() if directory else path.write_bytes(b"x")

    with posix_handles.PosixDirectory.open_root(root_path) as root:
        assert [entry.is_reparse_point for entry in root.entries()] == [False]
        os.replace(root_path / "child", tmp_path / "moved")
        (root_path / "child").symlink_to(outside)

        with pytest.raises(InputViolation, match="symlink_not_allowed"):
            root.open_child("child", directory=directory)


def test_a_file_swapped_for_a_named_pipe_is_rejected_without_blocking(tmp_path):
    os.mkfifo(tmp_path / "block.xml")

    with posix_handles.PosixDirectory.open_root(tmp_path) as root:
        with pytest.raises(InputViolation, match="not a regular file"):
            root.open_child("block.xml", directory=False)


def test_a_linked_root_is_rejected(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")

    with pytest.raises(InputViolation, match="symlink_not_allowed"):
        posix_handles.PosixDirectory.open_root(tmp_path / "link")


def test_a_missing_root_is_rejected(tmp_path):
    with pytest.raises(InputViolation, match="unreadable_input"):
        posix_handles.PosixDirectory.open_root(tmp_path / "missing")


def test_a_read_returns_one_extra_byte_for_a_larger_file(tmp_path):
    (tmp_path / "block.xml").write_bytes(b"x" * 11)

    with posix_handles.PosixDirectory.open_root(tmp_path) as root:
        with root.open_child("block.xml", directory=False) as handle:
            assert handle.read_limited(10) == b"x" * 11


def test_a_closed_handle_is_rejected(tmp_path):
    root = posix_handles.PosixDirectory.open_root(tmp_path)
    root.close()

    with pytest.raises(InputViolation, match="already closed"):
        root.entries()


def test_directory_input_fails_closed_without_descriptor_support(monkeypatch, tmp_path, capsys):
    (tmp_path / "block.xml").write_bytes(b"<Document/>")
    monkeypatch.setattr(os, "supports_dir_fd", frozenset())

    with pytest.raises(InputViolation, match="unsupported_platform"):
        discover_input_files(tmp_path, recursive=True)
    assert cli.main([str(tmp_path), "-q"]) == 1
    assert "INPUT_REJECTED" in capsys.readouterr().err
