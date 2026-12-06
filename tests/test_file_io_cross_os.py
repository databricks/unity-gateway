"""Windows native file-operation contracts, also exercised on POSIX hosts."""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.owners import TestOwner
from ucode.os_compatibility import file_io_cross_os as files


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
def test_windows_reader_normalizes_path_and_shares_delete(monkeypatch, tmp_path):
    path = tmp_path / "snapshot.json"
    seen = []

    def create_file(name, access, sharing, security, disposition, attributes, template):
        assert isinstance(name, str)
        seen.append((name, access, sharing))
        return 0x123456789

    kernel32 = SimpleNamespace(CreateFileW=create_file)
    monkeypatch.setattr(files, "_windows_api", lambda: kernel32, raising=False)
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(open_osfhandle=lambda *_: 42))
    monkeypatch.setattr(os, "O_BINARY", 0x8000, raising=False)
    with monkeypatch.context() as windows:
        windows.setattr(sys, "platform", "win32")
        fd = files._open_shared_read(path, 0)
    assert fd == 42
    assert seen == [(str(path), 0x80000000, 0x7)]


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
@pytest.mark.parametrize("succeeds", [True, False])
def test_windows_replace_uses_posix_flags_and_closes_the_source_handle(
    succeeds, monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    source = str(tmp_path / "temp.json")
    destination = Path("unused") / ".." / "snapshot-\U0001f680.json"
    closed = []
    requests = []
    failure = PermissionError("native rename failed")

    class RenameHeader(ctypes.Structure):
        _fields_ = [
            ("flags", ctypes.c_uint32),
            ("root", ctypes.c_void_p),
            ("length", ctypes.c_uint32),
            ("name", ctypes.c_uint16 * 1),
        ]

    def create_file(name, access, sharing, security, disposition, attributes, template):
        assert name == source
        assert access == 0x00010000  # DELETE
        assert sharing == 0x7
        return 0x123456789

    def rename(handle, information_class, buffer, size):
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            assert (
                RenameHeader.flags.offset,
                RenameHeader.root.offset,
                RenameHeader.length.offset,
                RenameHeader.name.offset,
            ) == (0, 8, 16, 20)
        info = ctypes.cast(buffer, ctypes.POINTER(RenameHeader)).contents
        assert size >= max(ctypes.sizeof(RenameHeader), RenameHeader.name.offset + info.length + 2)
        assert (
            ctypes.c_uint16.from_buffer(buffer, RenameHeader.name.offset + info.length).value == 0
        )
        name = ctypes.string_at(ctypes.addressof(info) + RenameHeader.name.offset, info.length)
        requests.append((handle, information_class, info.flags, info.root, name))
        return succeeds

    kernel32 = SimpleNamespace(
        CreateFileW=create_file, SetFileInformationByHandle=rename, CloseHandle=closed.append
    )
    monkeypatch.setattr(files, "_windows_api", lambda: kernel32, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda code: failure, raising=False)
    with monkeypatch.context() as windows:
        windows.setattr(sys, "platform", "win32")
        if succeeds:
            files.replace_file(source, destination)
        else:
            with pytest.raises(PermissionError) as raised:
                files.replace_file(source, destination)
            assert raised.value is failure
    expected_name = str(tmp_path / "snapshot-\U0001f680.json").encode("utf-16-le")
    assert requests == [(0x123456789, 22, 3, None, expected_name)]
    assert closed == [0x123456789]


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
@pytest.mark.parametrize("error", [50, 87], ids=["not-supported", "invalid-parameter"])
def test_unsupported_windows_rename_preserves_legacy_replacement(error, monkeypatch, tmp_path):
    source = tmp_path / "source.json"
    destination = tmp_path / "destination.json"
    source.write_text("new snapshot")
    destination.write_text("old snapshot")
    closed = []
    kernel32 = SimpleNamespace(
        CreateFileW=lambda *_: 123,
        SetFileInformationByHandle=lambda *_: False,
        CloseHandle=closed.append,
    )
    monkeypatch.setattr(files, "_windows_api", lambda: kernel32)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: error, raising=False)
    monkeypatch.setattr(
        ctypes, "WinError", lambda code: OSError(code, "unsupported"), raising=False
    )
    replace = os.replace

    def replace_after_close(old, new):
        assert closed == [123]
        replace(old, new)

    monkeypatch.setattr(files.os, "replace", replace_after_close)
    with monkeypatch.context() as windows:
        windows.setattr(sys, "platform", "win32")
        files.replace_file(str(source), destination)
    assert destination.read_text() == "new snapshot"
    assert not source.exists()
