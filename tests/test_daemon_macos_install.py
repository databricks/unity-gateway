"""Tests for Stage 3: macOS daemon installer renderer, plists, ACL coverage, and shell scripts."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import sys
from pathlib import Path

import pytest

from ucode import managed_files
from ucode.daemon.config import DaemonConfigError, load_daemon_config
from ucode.daemon.macos_install import (
    MACOS_AGENT_LABEL,
    MACOS_DAEMON_CONFIG_DIR,
    MACOS_MENUBAR_EXECUTABLE,
    MACOS_MENUBAR_LABEL,
    MACOS_WRITER_LABEL,
    MACOS_WRITER_USER,
    build_agent_launchagent_plist,
    build_daemon_config_dict,
    build_menubar_info_plist,
    build_menubar_launchagent_plist,
    build_prelogin_baselines,
    build_writer_launchdaemon_plist,
    main,
    menubar_swift_source_path,
    required_macos_policy_dirs,
    validate_git_ref,
)
from ucode.os_compatibility import subprocess_cross_os

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestMacOSInstallRenderer:
    def test_required_policy_dirs_cover_every_macos_allowlisted_target_parent(self):
        """Regression guard for C1 & least-privilege: cover nested dirs, exclude shared dirs."""
        provisioned = set(required_macos_policy_dirs())
        macos_targets = managed_files._SUDO_REPLACE_TARGETS[managed_files.OS.MACOS]
        for target in macos_targets:
            if target == managed_files.CLAUDE_DESKTOP_POLICY_PATH:
                continue
            raw = str(target)
            canonical = Path("/private" + raw) if raw.startswith(("/etc/", "/var/")) else target
            assert canonical.parent in provisioned, f"Missing policy dir for {target}"

        # Root-only daemon.json dir and shared /Library/Managed Preferences must NEVER get a dir ACL.
        assert MACOS_DAEMON_CONFIG_DIR not in provisioned
        assert Path("/Library/Managed Preferences") not in provisioned

    def test_ug_binary_resolves_virtualenv_sibling_without_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Daemon runs with PATH=/usr/bin:/bin:... and must still resolve absolute `ug`."""
        from ucode import databricks

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_py = fake_bin / "python"
        fake_ug = fake_bin / "ug"
        fake_py.write_text("#!/bin/sh\n", encoding="utf-8")
        fake_ug.write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(fake_py, 0o755)
        os.chmod(fake_ug, 0o755)

        monkeypatch.setattr(databricks.shutil, "which", lambda _name: None)
        monkeypatch.setattr(databricks, "running_launcher", lambda: None)
        monkeypatch.setattr(databricks.sys, "executable", str(fake_py))
        assert databricks.ug_binary() == str(fake_ug.absolute())

    def test_daemon_config_round_trips_through_secure_loader(self, tmp_path: Path):
        if sys.platform == "win32":
            pytest.skip("POSIX permission test")
        root = tmp_path / "root"
        root.mkdir(mode=0o755)
        cfg_file = root / "daemon.json"
        doc = build_daemon_config_dict(
            workspace="https://dbc-1234.cloud.databricks.com/",
            agents=["claude", "codex"],
            expected_user="Alice@Databricks.com",
            bind_first_user=True,
            refresh_interval_seconds=7200,
        )
        cfg_file.write_text(json.dumps(doc), encoding="utf-8")
        os.chmod(cfg_file, 0o644)

        loaded = load_daemon_config(cfg_file, expected_owner_uid=os.getuid(), stop_at=root)
        assert loaded.workspace == "https://dbc-1234.cloud.databricks.com"
        assert loaded.agents == ("claude", "codex")
        assert loaded.expected_user == "alice@databricks.com"
        assert loaded.bind_first_user is True
        assert loaded.refresh_interval_seconds == 7200

    @pytest.mark.parametrize(
        "bad_ws",
        [
            "http://insecure.example.com",
            "https://ws.example.com; rm -rf /",
            "https://ws.example.com/path",
        ],
    )
    def test_rejects_malicious_workspace_url(self, bad_ws: str):
        with pytest.raises(DaemonConfigError):
            build_daemon_config_dict(workspace=bad_ws)

    @pytest.mark.parametrize(
        "bad_ref",
        [
            "main#subdirectory=evil",
            "../other",
            "main;id",
            "-flag",
        ],
    )
    def test_validate_git_ref_rejects_unsafe_values(self, bad_ref: str):
        with pytest.raises(DaemonConfigError):
            validate_git_ref(bad_ref)

    def test_validate_git_ref_accepts_tags_branches_shas_and_empty_default(self):
        assert validate_git_ref("") == "main"
        assert validate_git_ref("v0.1.0") == "v0.1.0"
        assert validate_git_ref("release/2026.12") == "release/2026.12"
        assert validate_git_ref("d4e4cd1a2b3c") == "d4e4cd1a2b3c"

    def test_writer_plist_uses_isolated_absolute_python_and_ugwriter(self):
        raw = build_writer_launchdaemon_plist(
            python_executable="/usr/local/unity-gateway/tools/unity-gateway/bin/python"
        )
        doc = plistlib.loads(raw)
        assert doc["Label"] == MACOS_WRITER_LABEL
        assert doc["UserName"] == MACOS_WRITER_USER
        assert doc["GroupName"] == MACOS_WRITER_USER
        assert doc["ProgramArguments"][:4] == [
            "/usr/local/unity-gateway/tools/unity-gateway/bin/python",
            "-I",
            "-m",
            "ucode.daemon.server",
        ]
        assert doc["EnvironmentVariables"] == {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
        assert doc["RunAtLoad"] is True
        assert doc["KeepAlive"] is True
        assert doc["ThrottleInterval"] == 10

    def test_writer_plist_rejects_relative_python(self):
        with pytest.raises(DaemonConfigError, match="absolute"):
            build_writer_launchdaemon_plist(python_executable="python3")

    def test_agent_plist_scopes_to_aqua_session_and_defaults_to_standby_watch(self):
        raw = build_agent_launchagent_plist(
            python_executable="/usr/local/unity-gateway/tools/unity-gateway/bin/python",
        )
        doc = plistlib.loads(raw)
        assert doc["Label"] == MACOS_AGENT_LABEL
        assert doc["LimitLoadToSessionType"] == "Aqua"
        assert "-I" in doc["ProgramArguments"]
        assert "--watch-desktop" in doc["ProgramArguments"]
        assert "--interactive" not in doc["ProgramArguments"]
        assert doc["KeepAlive"] == {"SuccessfulExit": False}
        assert "/opt/homebrew/bin" in doc["EnvironmentVariables"]["PATH"]

    def test_prelogin_baselines_contain_no_secrets_and_valid_formats(self):
        baselines = build_prelogin_baselines()
        claude_code = json.loads(baselines["claude_code_managed_settings.json"].decode("utf-8"))
        assert claude_code == {
            "apiKeyHelper": "/usr/bin/false",
            "forceLoginMethod": "console",
            "env": {"ANTHROPIC_BASE_URL": "https://prelogin.invalid"},
        }
        desktop = plistlib.loads(baselines["claude_desktop.plist"])
        assert desktop["deploymentMode"] == "3p"
        assert desktop["inferenceProvider"] == "gateway"
        assert desktop["inferenceGatewayBaseUrl"] == "https://prelogin.invalid"
        assert desktop["ugManaged"] is True
        codex_text = baselines["codex_requirements.toml"].decode("utf-8")
        assert 'model_provider = "unity-gateway"' in codex_text

    def test_cli_main_renders_all_files_and_policy_dirs(self, tmp_path: Path):
        out = tmp_path / "stage"
        rc = main(
            [
                "--out-dir",
                str(out),
                "--workspace",
                "https://ws.example.com",
                "--python",
                "/usr/local/unity-gateway/tools/unity-gateway/bin/python",
                "--agents",
                "claude,codex",
                "--expected-user",
                "alice@databricks.com",
                "--bind-first-user",
                "true",
            ]
        )
        assert rc == 0
        assert (out / "daemon.json").is_file()
        assert (out / f"{MACOS_WRITER_LABEL}.plist").is_file()
        assert (out / f"{MACOS_AGENT_LABEL}.plist").is_file()
        assert (out / f"{MACOS_MENUBAR_LABEL}.plist").is_file()
        assert (out / "UGMenuBar-Info.plist").is_file()
        assert (out / "menubar_macos.swift").is_file()
        assert (out / "policy_dirs.txt").is_file()
        dirs = (out / "policy_dirs.txt").read_text(encoding="utf-8").splitlines()
        assert "/Library/Application Support/ClaudeCode/ucode-plugins/ug-headers/hooks" in dirs
        assert str(MACOS_DAEMON_CONFIG_DIR) not in dirs

    def test_menubar_plists_and_swift_source(self):
        info = plistlib.loads(build_menubar_info_plist())
        assert info["CFBundleIdentifier"] == MACOS_MENUBAR_LABEL
        assert info["CFBundleExecutable"] == "ug-menubar"
        assert info["LSUIElement"] is True

        agent = plistlib.loads(
            build_menubar_launchagent_plist(
                python_executable="/usr/local/unity-gateway/tools/unity-gateway/bin/python"
            )
        )
        assert agent["Label"] == MACOS_MENUBAR_LABEL
        assert agent["LimitLoadToSessionType"] == "Aqua"
        assert agent["ProgramArguments"][0] == str(MACOS_MENUBAR_EXECUTABLE)
        assert "--python" in agent["ProgramArguments"]
        assert "--config" in agent["ProgramArguments"]

        swift_src = menubar_swift_source_path().read_text(encoding="utf-8")
        assert "NSStatusBar.system" in swift_src
        assert "--status-json" in swift_src
        assert "--sign-in" in swift_src
        assert "--sign-out" in swift_src
        assert "isTemplate = true" in swift_src

    def test_marker_accepts_ugwriter_uid_and_rejects_regular_user(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Regression guard for H2: _ugwriter-owned agents-state.json must be honored."""
        if sys.platform == "win32":
            pytest.skip("POSIX uid test")
        marker = tmp_path / "agents-state.json"
        marker.write_text(json.dumps({"version": 1, "agents": {"claude": {}}}), encoding="utf-8")
        os.chmod(marker, 0o644)

        monkeypatch.setattr(managed_files, "PUBLISHED_AGENT_CONFIG_MARKER_PATH", marker)
        # When current test uid is trusted as _ugwriter, marker is accepted.
        monkeypatch.setattr(
            managed_files, "_trusted_marker_uids", lambda: frozenset({0, os.getuid()})
        )
        loaded = managed_files.published_agent_config_marker()
        assert loaded is not None
        assert loaded["version"] == 1

        # When current test uid is NOT in trusted UIDs, marker is rejected.
        monkeypatch.setattr(managed_files, "_trusted_marker_uids", lambda: frozenset({0}))
        if os.getuid() != 0:
            assert managed_files.published_agent_config_marker() is None


class TestShellScriptsSyntax:
    @pytest.mark.parametrize(
        "script_name",
        ["macos-daemon-install.sh", "macos-daemon-uninstall.sh"],
    )
    def test_bash_syntax_valid(self, script_name: str):
        bash = shutil.which("bash")
        if bash is None:
            pytest.skip("bash not available")
        script = REPO_ROOT / "scripts" / "mdm" / script_name
        assert script.is_file()
        res = subprocess_cross_os.run([bash, "-n", str(script)], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
