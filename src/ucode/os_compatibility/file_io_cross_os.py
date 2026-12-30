"""Atomic file replacement and snapshot readers across platforms."""

from __future__ import annotations

import os
import sys
from functools import cache
from pathlib import Path
from typing import BinaryIO, TextIO


@cache
def _windows_api():
    if sys.platform != "win32":
        raise OSError("Windows file APIs are unavailable")

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.SetFileInformationByHandle.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    )
    kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    return kernel32


def _open_windows_file(path: str | Path, access: int) -> int:
    if sys.platform != "win32":
        raise OSError("Windows file APIs are unavailable")

    import ctypes

    share_read_write_delete = 0x7
    open_existing = 3
    file_attribute_normal = 0x80
    handle = _windows_api().CreateFileW(
        os.fspath(path),
        access,
        share_read_write_delete,
        None,
        open_existing,
        file_attribute_normal,
        None,
    )
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def _open_shared_read(path: str | Path, flags: int) -> int:
    if sys.platform != "win32":
        return os.open(path, flags)

    import msvcrt

    # Ordinary Python open() omits FILE_SHARE_DELETE and prevents replacing a live snapshot.
    handle = _open_windows_file(path, 0x80000000)  # GENERIC_READ
    try:
        return msvcrt.open_osfhandle(handle, flags | os.O_BINARY)
    except OSError:
        _windows_api().CloseHandle(handle)
        raise


def open_text_read_shared(path: Path) -> TextIO:
    """Read a UTF-8 snapshot while allowing writers to replace the path."""
    return open(path, encoding="utf-8", opener=_open_shared_read)


def open_binary_read_shared(path: Path) -> BinaryIO:
    """Read bytes while allowing writers to replace the snapshot."""
    return open(path, "rb", opener=_open_shared_read)


def replace_file(source: str, destination: Path) -> None:
    """Atomically replace a path, including an open shared-delete Windows snapshot."""
    if sys.platform != "win32":
        os.replace(source, destination)
        return

    import ctypes

    class RenameInfo(ctypes.Structure):
        _fields_ = [
            ("Flags", ctypes.c_uint32),
            ("RootDirectory", ctypes.c_void_p),
            ("FileNameLength", ctypes.c_uint32),
            ("FileName", ctypes.c_uint16 * 1),
        ]

    name = os.path.abspath(destination).encode("utf-16-le")
    # The Win32 path translator requires a trailing WCHAR NUL, excluded from FileNameLength.
    buffer = ctypes.create_string_buffer(
        max(ctypes.sizeof(RenameInfo), RenameInfo.FileName.offset + len(name) + 2)
    )
    info = ctypes.cast(buffer, ctypes.POINTER(RenameInfo)).contents
    # MoveFileEx (os.replace) cannot replace an open destination, even with delete sharing.
    info.Flags = 0x1 | 0x2  # FILE_RENAME_REPLACE_IF_EXISTS | FILE_RENAME_POSIX_SEMANTICS
    info.FileNameLength = len(name)
    ctypes.memmove(ctypes.addressof(buffer) + RenameInfo.FileName.offset, name, len(name))
    kernel32 = _windows_api()
    handle = _open_windows_file(source, 0x00010000)  # DELETE
    unsupported = False
    try:
        if not kernel32.SetFileInformationByHandle(
            handle, 22, buffer, len(buffer)
        ):  # FileRenameInfoEx
            error = ctypes.get_last_error()
            if error not in (50, 87):  # ERROR_NOT_SUPPORTED, ERROR_INVALID_PARAMETER
                raise ctypes.WinError(error)
            unsupported = True
    finally:
        kernel32.CloseHandle(handle)
    if unsupported:
        # Preserve legacy writes on filesystems without POSIX rename support.
        os.replace(source, destination)
