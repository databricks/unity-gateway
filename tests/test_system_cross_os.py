"""Tests for cross-platform process-rights and machine-wide folder queries."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import ucode.os_compatibility.system_cross_os as system_cross_os

# Captured before the autouse conftest guard replaces it with a stub that always says "not admin".
_REAL_IS_ADMIN = system_cross_os.is_admin


@pytest.mark.parametrize(("shell_result", "expected"), [(1, True), (0, False)])
def test_is_admin_on_windows_asks_the_shell(monkeypatch, shell_result, expected):
    shell32 = SimpleNamespace(IsUserAnAdmin=lambda: shell_result)
    monkeypatch.setattr(system_cross_os.sys, "platform", "win32")
    monkeypatch.setitem(
        system_cross_os.sys.modules,
        "ctypes",
        SimpleNamespace(windll=SimpleNamespace(shell32=shell32)),
    )

    assert _REAL_IS_ADMIN() is expected


@pytest.mark.parametrize(("euid", "expected"), [(0, True), (1000, False)])
def test_is_admin_elsewhere_means_root(monkeypatch, euid, expected):
    monkeypatch.setattr(system_cross_os.sys, "platform", "linux")
    monkeypatch.setattr(system_cross_os.os, "geteuid", lambda: euid, raising=False)

    assert _REAL_IS_ADMIN() is expected


@pytest.mark.parametrize(
    ("program_w6432", "program_files", "expected"),
    [
        (r"D:\Programs", r"D:\Programs (x86)", Path(r"D:\Programs")),
        (None, r"D:\Programs", Path(r"D:\Programs")),
        (None, None, Path(r"C:\Program Files")),
    ],
)
def test_windows_program_files_dir_prefers_the_64_bit_folder(
    monkeypatch, program_w6432, program_files, expected
):
    for name, value in (("ProgramW6432", program_w6432), ("ProgramFiles", program_files)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    assert system_cross_os.windows_program_files_dir() == expected


@pytest.mark.parametrize(
    ("program_data", "expected"),
    [(r"D:\Data", Path(r"D:\Data")), (None, Path(r"C:\ProgramData"))],
)
def test_windows_program_data_dir(monkeypatch, program_data, expected):
    if program_data is None:
        monkeypatch.delenv("ProgramData", raising=False)
    else:
        monkeypatch.setenv("ProgramData", program_data)

    assert system_cross_os.windows_program_data_dir() == expected


@pytest.mark.parametrize(
    ("system_root", "expected"),
    [(r"D:\Windows", Path(r"D:\Windows") / "System32"), (None, Path(r"C:\Windows") / "System32")],
)
def test_windows_system32_dir(monkeypatch, system_root, expected):
    if system_root is None:
        monkeypatch.delenv("SystemRoot", raising=False)
    else:
        monkeypatch.setenv("SystemRoot", system_root)

    assert system_cross_os.windows_system32_dir() == expected


@pytest.mark.parametrize(
    ("platform", "system_drive", "expected"),
    [
        ("linux", None, Path("/home")),
        ("darwin", None, Path("/Users")),
        ("win32", "D:", Path("D:\\") / "Users"),
        ("win32", None, Path("C:\\") / "Users"),
        ("freebsd14", None, None),
    ],
)
def test_user_profiles_dir(monkeypatch, platform, system_drive, expected):
    monkeypatch.setattr(system_cross_os.sys, "platform", platform)
    if system_drive is None:
        monkeypatch.delenv("SystemDrive", raising=False)
    else:
        monkeypatch.setenv("SystemDrive", system_drive)

    assert system_cross_os.user_profiles_dir() == expected


def test_process_running():
    assert system_cross_os.process_running(os.getpid())
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert not system_cross_os.process_running(child.pid)
    assert not system_cross_os.process_running(0)


@pytest.mark.skipif(sys.platform != "win32", reason="reads a Windows process's image")
def test_process_image_reads_a_running_processs_executable():
    # A venv's python.exe can be a launcher for the base interpreter, which is then this process.
    image = Path(system_cross_os.process_image(os.getpid()) or "")
    assert image.is_file() and image.name.lower() == Path(sys.executable).name.lower(), image
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert system_cross_os.process_image(child.pid) is None
    assert system_cross_os.process_image(0) is None


@pytest.mark.skipif(sys.platform == "win32", reason="the other platforms have no reader")
def test_process_image_is_windows_only():
    assert system_cross_os.process_image(os.getpid()) is None
