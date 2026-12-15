"""Whether the other end of a loopback TCP connection belongs to this process's user."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from ucode.os_compatibility import subprocess_cross_os

_LOOPBACK_HEX = "0100007F"
_LSOF_TIMEOUT_S = 5.0


def same_user(peer_port: int, server_port: int) -> bool:
    """Whether the process that opened ``127.0.0.1:peer_port`` -> ``127.0.0.1:server_port`` runs
    as this process's user. Unknown counts as another user."""
    try:
        if sys.platform == "win32":
            return _windows_same_user(peer_port, server_port)
        if sys.platform == "darwin":
            return _macos_same_user(peer_port, server_port)
        return _linux_same_user(peer_port, server_port)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _linux_same_user(
    peer_port: int, server_port: int, tables: tuple[Path, ...] = (Path("/proc/net/tcp"),)
) -> bool:
    local = f"{_LOOPBACK_HEX}:{peer_port:04X}"
    remote = f"{_LOOPBACK_HEX}:{server_port:04X}"
    for table in tables:
        for line in table.read_text(encoding="ascii").splitlines()[1:]:
            fields = line.split()
            # Only an established socket: a closed one in TIME_WAIT belongs to no process.
            if len(fields) > 7 and fields[1:4] == [local, remote, "01"]:
                return int(fields[7]) == os.getuid()
    return False


def _macos_same_user(peer_port: int, server_port: int) -> bool:
    # Run as a standard user, lsof lists only that user's own processes' sockets.
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    result = subprocess_cross_os.run(
        [lsof, "-nP", "-a", f"-iTCP@127.0.0.1:{peer_port}", "-sTCP:ESTABLISHED", "-Fun"],
        capture_output=True,
        text=True,
        check=False,
        timeout=_LSOF_TIMEOUT_S,
    )
    return _lsof_has_peer(result.stdout, peer_port, server_port, os.getuid())


def _lsof_has_peer(output: str, peer_port: int, server_port: int, uid: int) -> bool:
    connection = f"127.0.0.1:{peer_port}->127.0.0.1:{server_port}"
    owner: int | None = None
    for line in output.splitlines():
        if line.startswith("u"):
            owner = int(line[1:]) if line[1:].isdigit() else None
        elif line.startswith("n") and line[1:] == connection and owner == uid:
            return True
    return False


def _windows_same_user(peer_port: int, server_port: int) -> bool:
    pid = _windows_connection_pid(peer_port, server_port)
    if pid is None:
        return False
    own = _windows_process_sid(None)
    other = _windows_process_sid(pid)
    return own is not None and other is not None and own == other


def _windows_connection_pid(peer_port: int, server_port: int) -> int | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class _Row(ctypes.Structure):
        _fields_ = [
            ("state", wintypes.DWORD),
            ("local_addr", wintypes.DWORD),
            ("local_port", wintypes.DWORD),
            ("remote_addr", wintypes.DWORD),
            ("remote_port", wintypes.DWORD),
            ("pid", wintypes.DWORD),
        ]

    iphlpapi = ctypes.WinDLL("iphlpapi")
    get_table = iphlpapi.GetExtendedTcpTable
    get_table.restype = wintypes.DWORD
    get_table.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
        wintypes.ULONG,
        ctypes.c_int,
        wintypes.ULONG,
    ]
    af_inet, tcp_table_owner_pid_connections, insufficient_buffer = 2, 4, 122
    size = wintypes.DWORD(0)
    buffer = None
    for _attempt in range(4):
        buffer = ctypes.create_string_buffer(size.value or 1)
        status = get_table(
            buffer, ctypes.byref(size), False, af_inet, tcp_table_owner_pid_connections, 0
        )
        if status == 0:
            break
        if status != insufficient_buffer:
            return None
    else:
        return None
    count = wintypes.DWORD.from_buffer(buffer).value
    rows = (_Row * count).from_buffer(buffer, ctypes.sizeof(wintypes.DWORD))
    loopback = 0x0100007F
    for row in rows:
        if (
            row.local_addr == loopback
            and row.remote_addr == loopback
            and _network_port(row.local_port) == peer_port
            and _network_port(row.remote_port) == server_port
        ):
            return int(row.pid)
    return None


def _network_port(value: int) -> int:
    # The table keeps a port in network byte order in the low 16 bits.
    return ((value & 0xFF) << 8) | ((value >> 8) & 0xFF)


def _windows_process_sid(pid: int | None) -> str | None:
    """The user SID of process ``pid`` (this process for None), or None when it can't be read,
    as for another user's process."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    process_query_limited_information, token_query, token_user = 0x1000, 0x0008, 1
    process = (
        kernel32.GetCurrentProcess()
        if pid is None
        else kernel32.OpenProcess(process_query_limited_information, False, pid)
    )
    if not process:
        return None
    token = wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(process, token_query, ctypes.byref(token)):
            return None
        try:
            size = wintypes.DWORD(0)
            advapi32.GetTokenInformation(token, token_user, None, 0, ctypes.byref(size))
            buffer = ctypes.create_string_buffer(size.value)
            if not size.value or not advapi32.GetTokenInformation(
                token, token_user, buffer, size, ctypes.byref(size)
            ):
                return None
            # TOKEN_USER starts with the SID_AND_ATTRIBUTES whose first field is the SID pointer.
            sid = ctypes.c_void_p.from_buffer(buffer).value
            text = wintypes.LPWSTR()
            if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
                return None
            try:
                return text.value
            finally:
                kernel32.LocalFree(text)
        finally:
            kernel32.CloseHandle(token)
    finally:
        if pid is not None:
            kernel32.CloseHandle(process)
