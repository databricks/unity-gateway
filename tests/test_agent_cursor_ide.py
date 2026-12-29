"""Tests for the Cursor IDE (desktop app) launcher and revert cleanup."""

from __future__ import annotations

import json
import os
import plistlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from ucode.agents import cursor
from ucode.agents.desktop import cursor_ide

WS = "https://example.databricks.com"


def _make_macos_cursor_app(tmp_path: Path, version: str) -> Path:
    app = tmp_path / "Cursor.app" / "Contents"
    binary = app / "MacOS" / "Cursor"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    with (app / "Info.plist").open("wb") as handle:
        plistlib.dump({"CFBundleShortVersionString": version}, handle)
    return binary


class TestIdeVersionDetection:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("3.34", (3, 34)),
            ("3.35.11", (3, 35, 11)),
            ("3.33.9-insider", (3, 33, 9)),
            ("unknown", None),
            ("", None),
        ],
    )
    def test_parse_ide_version(self, raw, expected):
        assert cursor_ide.parse_ide_version(raw) == expected

    def test_reads_version_from_macos_info_plist(self, tmp_path, monkeypatch):
        binary = _make_macos_cursor_app(tmp_path, "3.35.11")
        monkeypatch.setattr(cursor_ide.sys, "platform", "darwin")
        assert cursor_ide.cursor_ide_version(binary) == (3, 35, 11)

    def test_reads_version_from_package_json(self, tmp_path, monkeypatch):
        binary = tmp_path / "cursor"
        binary.write_text("", encoding="utf-8")
        pkg = tmp_path / "resources" / "app" / "package.json"
        pkg.parent.mkdir(parents=True)
        pkg.write_text(json.dumps({"version": "3.34.0"}), encoding="utf-8")
        monkeypatch.setattr(cursor_ide.sys, "platform", "linux")
        assert cursor_ide.cursor_ide_version(binary) == (3, 34, 0)

    def test_falls_back_to_cli_version_flag(self, tmp_path, monkeypatch):
        binary = tmp_path / "cursor"
        binary.write_text("", encoding="utf-8")
        seen: dict[str, object] = {}
        monkeypatch.setattr(cursor_ide.sys, "platform", "linux")

        def fake_run(*a, **k):
            seen["timeout"] = k["timeout"]
            return SimpleNamespace(returncode=0, stdout="3.35.2\nabcdef\nx64\n")

        monkeypatch.setattr(cursor_ide.subprocess_cross_os, "run", fake_run)
        assert cursor_ide.cursor_ide_version(binary) == (3, 35, 2)
        assert seen["timeout"] == 10

    def test_require_gateway_ide_version_accepts_3_34_and_newer(self, tmp_path, monkeypatch):
        binary = _make_macos_cursor_app(tmp_path, "3.34.0")
        monkeypatch.setattr(cursor_ide.sys, "platform", "darwin")
        assert cursor_ide.require_gateway_ide_version(binary) == (3, 34, 0)

    def test_require_gateway_ide_version_rejects_older_version(self, tmp_path, monkeypatch):
        binary = _make_macos_cursor_app(tmp_path, "3.33.9")
        monkeypatch.setattr(cursor_ide.sys, "platform", "darwin")
        with pytest.raises(RuntimeError, match=r"3\.34"):
            cursor_ide.require_gateway_ide_version(binary)

    def test_require_gateway_ide_version_rejects_unreadable_version(self, tmp_path, monkeypatch):
        binary = tmp_path / "cursor"
        binary.write_text("", encoding="utf-8")
        monkeypatch.setattr(cursor_ide.sys, "platform", "linux")
        monkeypatch.setattr(
            cursor_ide.subprocess_cross_os,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=1, stdout=""),
        )
        with pytest.raises(RuntimeError, match=r"3\.34"):
            cursor_ide.require_gateway_ide_version(binary)


class TestBinaryDiscovery:
    def test_respects_env_override(self, tmp_path, monkeypatch):
        binary = tmp_path / "CustomCursor"
        binary.write_text("", encoding="utf-8")
        monkeypatch.setenv(cursor_ide.CURSOR_IDE_BIN_ENV, os.fspath(binary))
        assert cursor_ide.find_cursor_ide_binary() == binary

    def test_missing_override_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.setenv(cursor_ide.CURSOR_IDE_BIN_ENV, os.fspath(tmp_path / "missing"))
        assert cursor_ide.find_cursor_ide_binary() is None

    def test_linux_skips_remote_cli_shim_on_path(self, tmp_path, monkeypatch):
        remote = tmp_path / ".cursor-server" / "bin" / "abc" / "bin" / "remote-cli" / "cursor"
        remote.parent.mkdir(parents=True)
        remote.write_text("#!/bin/sh\n", encoding="utf-8")
        shim = tmp_path / "bin" / "cursor"
        shim.parent.mkdir(parents=True)
        shim.symlink_to(remote)
        monkeypatch.delenv(cursor_ide.CURSOR_IDE_BIN_ENV, raising=False)
        monkeypatch.setattr(cursor_ide.sys, "platform", "linux")
        monkeypatch.setattr(cursor_ide.shutil, "which", lambda _name: os.fspath(shim))
        monkeypatch.setattr(
            cursor_ide.Path,
            "is_file",
            lambda self: self in {shim, remote},
        )
        assert cursor_ide.find_cursor_ide_binary(home=tmp_path) is None


class TestLaunchAndRevert:
    def test_rejects_when_cursor_already_running(self, tmp_path, monkeypatch):
        binary = _make_macos_cursor_app(tmp_path, "3.35.11")
        monkeypatch.setattr(cursor_ide.sys, "platform", "darwin")
        monkeypatch.setattr(cursor_ide.shutil, "which", lambda name: "/usr/bin/pgrep")
        monkeypatch.setattr(
            cursor_ide.subprocess_cross_os,
            "run",
            lambda argv, **k: (
                SimpleNamespace(returncode=0, stdout="12345\n")
                if argv[1:] == ["-x", "Cursor"]
                else SimpleNamespace(returncode=1, stdout="")
            ),
        )
        with pytest.raises(RuntimeError, match="already running"):
            cursor_ide.launch({"workspace": WS}, [], binary=binary)

    def test_rejects_stale_grok_agents_daemon(self, tmp_path, monkeypatch):
        binary = _make_macos_cursor_app(tmp_path, "3.35.11")
        monkeypatch.setattr(cursor_ide.sys, "platform", "darwin")
        monkeypatch.setattr(cursor_ide.shutil, "which", lambda name: "/usr/bin/pgrep")

        def fake_run(argv, **kwargs):
            if argv[1:] == ["-x", "grok-agents"]:
                return SimpleNamespace(returncode=0, stdout="72373\n")
            return SimpleNamespace(returncode=1, stdout="")

        monkeypatch.setattr(cursor_ide.subprocess_cross_os, "run", fake_run)
        with pytest.raises(RuntimeError, match=r"kill 72373"):
            cursor_ide.launch({"workspace": WS}, [], binary=binary)

    def test_launch_writes_helper_and_spawns_detached_with_env(self, tmp_path, monkeypatch):
        binary = _make_macos_cursor_app(tmp_path, "3.35.11")
        monkeypatch.setattr(cursor_ide.sys, "platform", "darwin")
        monkeypatch.setattr(cursor, "APP_DIR", tmp_path)
        monkeypatch.setattr(cursor_ide, "_check_no_running_cursor_ide", lambda _b: None)
        monkeypatch.setattr(cursor_ide, "_check_no_stale_agent_host", lambda: None)

        token_calls: list[tuple[str, str | None]] = []
        monkeypatch.setattr(
            cursor_ide,
            "get_databricks_token",
            lambda ws, prof=None: token_calls.append((ws, prof)) or "tok",
        )

        spawns: list[tuple[list[str], str | None, str | None]] = []

        def fake_spawn(argv, *, env=None):
            spawns.append(
                (
                    argv,
                    env.get(cursor.CURSOR_GATEWAY_HELPER_ENV) if env else None,
                    env.get(cursor.CURSOR_GATEWAY_HELPER_TTL_ENV) if env else None,
                )
            )

        monkeypatch.setattr(cursor_ide, "spawn_detached", fake_spawn)
        monkeypatch.delenv(cursor.CURSOR_GATEWAY_HELPER_ENV, raising=False)
        monkeypatch.delenv(cursor.CURSOR_GATEWAY_HELPER_TTL_ENV, raising=False)

        cursor_ide.launch(
            {"workspace": WS, "profile": "work", "use_pat": False},
            ["/path/to/repo"],
            binary=binary,
        )

        expected_helper = os.fspath(cursor.gateway_helper_path(tmp_path))
        assert token_calls == [(WS, "work")]
        assert Path(expected_helper).is_file()
        assert cursor.CURSOR_GATEWAY_HELPER_ENV not in os.environ
        assert cursor.CURSOR_GATEWAY_HELPER_TTL_ENV not in os.environ
        assert spawns == [
            (
                [os.fspath(binary), "/path/to/repo"],
                expected_helper,
                str(cursor.CURSOR_GATEWAY_HELPER_TTL_MS),
            )
        ]

    def test_launch_wraps_spawn_os_error_as_runtime_error(self, tmp_path, monkeypatch):
        binary = _make_macos_cursor_app(tmp_path, "3.35.11")
        monkeypatch.setattr(cursor_ide.sys, "platform", "darwin")
        monkeypatch.setattr(cursor, "APP_DIR", tmp_path)
        monkeypatch.setattr(cursor_ide, "_check_no_running_cursor_ide", lambda _b: None)
        monkeypatch.setattr(cursor_ide, "_check_no_stale_agent_host", lambda: None)
        monkeypatch.setattr(cursor_ide, "get_databricks_token", lambda ws, prof=None: "tok")

        def fail_spawn(argv, *, env=None):
            raise PermissionError("not executable")

        monkeypatch.setattr(cursor_ide, "spawn_detached", fail_spawn)

        with pytest.raises(RuntimeError, match="Failed to launch Cursor IDE"):
            cursor_ide.launch({"workspace": WS}, [], binary=binary)

    def test_revert_removes_helper(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cursor, "APP_DIR", tmp_path)
        helper = cursor.write_gateway_helper({"workspace": WS}, app_dir=tmp_path)
        assert helper.is_file()

        assert cursor_ide.revert_cursor_ide() == "removed"
        assert not helper.exists()
        assert cursor_ide.revert_cursor_ide() == "unchanged"

    def test_ide_only_install_is_detected_for_mcp_and_cimd(self, tmp_path, monkeypatch):
        from ucode import mcp

        binary = _make_macos_cursor_app(tmp_path, "3.35.11")
        monkeypatch.setattr(cursor_ide.sys, "platform", "darwin")
        monkeypatch.setattr(mcp.shutil, "which", lambda _name: None)
        monkeypatch.setattr(cursor.shutil, "which", lambda _name: None)
        monkeypatch.setattr(
            cursor.subprocess_cross_os,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=1, stdout=""),
        )
        monkeypatch.setattr(cursor_ide, "find_cursor_ide_binary", lambda: binary)

        assert mcp._mcp_cli_available("cursor") is True
        assert cursor.supports_cimd() is True
