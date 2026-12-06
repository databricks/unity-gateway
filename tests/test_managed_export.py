"""Tests for `ucode export` and its :mod:`ucode.managed_export` backing module.

`export` is read-only and offline: it dumps the locally stored managed config (the raw
`CodingAgentConfig` the gateway returned) as portable JSON, minus server-owned metadata. These
focus on the parts that must not regress — a clean machine-readable stdout stream, byte-identical
file output, atomic replacement that never truncates on failure, exclusion of server-owned fields,
and the absence of any auth/admin/network call.
"""

from __future__ import annotations

import contextlib
import json
import re
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

import ucode.config_io as config_io_mod
import ucode.managed_config as managed_config_mod
import ucode.managed_export as export_mod
from tests.owners import TestOwner
from ucode.cli import app
from ucode.managed_config import normalize_managed_config
from ucode.managed_setup import validate_manifest

runner = CliRunner()

WORKSPACE = "https://ws.example.com"

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# The raw CodingAgentConfig as the gateway returns it (what managed-config.json stores).
# Carries server-owned metadata (name, update_time, ...) that export must strip.
FULL_RAW_CONFIG = {
    "name": "coding-agent-configs/abc123",
    "spec_version": 1,
    "update_time": "2026-09-11T16:09:31.820Z",
    "retrieved_time": "2026-09-11T19:22:49.491Z",
    "created_user_id": 74233111714547,
    "default_agent": "CODING_AGENT_CLAUDE_CODE",
    "enabled_agents": [
        {
            "agent": "CODING_AGENT_CLAUDE_CODE",
            "config": {"default_models": {"default_model": "system.ai.claude-opus-4-8"}},
        },
        {
            "agent": "CODING_AGENT_CODEX",
            "config": {"default_models": {"default_model": "system.ai.gpt-5-6"}},
        },
    ],
    "mcp_servers": {"names": ["system.ai.slack"]},
    "skills": {"names": ["main.default.triage"]},
}

# Server-assigned metadata export strips; the rest of FULL_RAW_CONFIG is emitted verbatim.
_STRIPPED = {"name", "update_time", "retrieved_time", "created_user_id"}
_EXPORTED_CONFIG = {k: v for k, v in FULL_RAW_CONFIG.items() if k not in _STRIPPED}

# A raw config that normalizes to something structurally invalid (claude enabled, no model).
INVALID_RAW_CONFIG = {"enabled_agents": [{"agent": "CODING_AGENT_CLAUDE_CODE", "config": {}}]}


@pytest.fixture(autouse=True)
def _isolate_settings(tmp_path, monkeypatch):
    """Point the managed-config file at a tmp dir so no test touches the real ~/.ucode."""
    monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
    monkeypatch.setattr(managed_config_mod, "MANAGED_CONFIG_PATH", tmp_path / "managed-config.json")
    monkeypatch.setattr(config_io_mod, "_dry_run", False)


@contextlib.contextmanager
def _with_config(config: dict | None, workspace: str | None = WORKSPACE):
    """Patch the module's local reads so a test controls the raw source config without disk/network."""
    with (
        patch.object(export_mod, "load_state", return_value={"workspace": workspace}),
        patch.object(export_mod, "load_managed_configuration", return_value=config),
    ):
        yield


class TestBuildPayload:
    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_excludes_server_owned_metadata(self):
        with _with_config(FULL_RAW_CONFIG):
            payload = export_mod.build_export_payload()
        for field in _STRIPPED:
            assert field not in payload
        # The rest of the raw config passes through verbatim (no translation).
        assert payload["default_agent"] == "CODING_AGENT_CLAUDE_CODE"
        assert payload["mcp_servers"] == {"names": ["system.ai.slack"]}
        assert payload["enabled_agents"] == FULL_RAW_CONFIG["enabled_agents"]

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_envelope_workspace_first_then_spec_version(self):
        with _with_config(FULL_RAW_CONFIG):
            payload = export_mod.build_export_payload()
        assert list(payload)[:2] == ["workspace", "spec_version"]
        assert payload["workspace"] == WORKSPACE
        assert payload["spec_version"] == 1

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_payload_is_raw_config_minus_server_fields(self):
        expected = {"workspace": WORKSPACE, "spec_version": 1, **_EXPORTED_CONFIG}
        with _with_config(FULL_RAW_CONFIG):
            assert export_mod.build_export_payload() == expected

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_export_spec_version_wins_over_raw_config_spec_version(self):
        # A raw config carrying its own spec_version must not override the export envelope's
        # EXPORT_SPEC_VERSION: the server-owned field is stripped before the spread.
        raw = {**FULL_RAW_CONFIG, "spec_version": 99}
        with _with_config(raw):
            payload = export_mod.build_export_payload()
        assert payload["spec_version"] == export_mod.EXPORT_SPEC_VERSION

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_exported_config_still_parses_and_validates(self):
        with _with_config(FULL_RAW_CONFIG):
            payload = export_mod.build_export_payload()
        config = {k: v for k, v in payload.items() if k not in ("workspace", "spec_version")}
        assert validate_manifest(normalize_managed_config(config), None) == []

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_no_config_is_actionable(self):
        with (
            patch.object(export_mod, "load_state", return_value={}),
            patch.object(export_mod, "load_managed_configuration", return_value=None),
        ):
            with pytest.raises(RuntimeError, match="No managed configuration found"):
                export_mod.build_export_payload()

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_invalid_config_is_rejected(self):
        with _with_config(INVALID_RAW_CONFIG):
            with pytest.raises(RuntimeError, match="not valid"):
                export_mod.build_export_payload()

    @pytest.mark.owner(test_owner=TestOwner.SUNISHSHETH2009)
    def test_mcp_sources_export_verbatim(self):
        raw = {**FULL_RAW_CONFIG, "mcp_servers": {"sources": ["system.ai.*", "main.exa.*"]}}
        with _with_config(raw):
            payload = export_mod.build_export_payload()
        assert payload["mcp_servers"] == {"sources": ["system.ai.*", "main.exa.*"]}

    @pytest.mark.owner(test_owner=TestOwner.SUNISHSHETH2009)
    @pytest.mark.parametrize("bad", ["", 3, " system.ai.* "])
    def test_raw_mcp_sources_are_validated_as_exported(self, bad):
        # Normalization drops or trims these entries, but export emits the raw list, so the raw
        # entry must be rejected rather than exported.
        raw = {**FULL_RAW_CONFIG, "mcp_servers": {"sources": ["system.ai.*", bad]}}
        with _with_config(raw):
            with pytest.raises(RuntimeError, match="mcp_servers.sources entries must be"):
                export_mod.build_export_payload()

    @pytest.mark.owner(test_owner=TestOwner.SUNISHSHETH2009)
    def test_malformed_mcp_source_is_reported_once(self):
        raw = {**FULL_RAW_CONFIG, "mcp_servers": {"sources": ["system.ai.*", "main.tools.c*"]}}
        with _with_config(raw):
            with pytest.raises(RuntimeError) as excinfo:
                export_mod.build_export_payload()
        assert str(excinfo.value).count("main.tools.c*") == 1

    @pytest.mark.owner(test_owner=TestOwner.SUNISHSHETH2009)
    def test_raw_skills_sources_are_rejected(self):
        raw = {**FULL_RAW_CONFIG, "skills": {"sources": ["system.ai.*"]}}
        with _with_config(raw):
            with pytest.raises(RuntimeError, match="skills.sources is not supported"):
                export_mod.build_export_payload()

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_falls_back_to_managed_state_workspace(self):
        managed_config_mod.save_managed_state(WORKSPACE, FULL_RAW_CONFIG)
        with patch.object(export_mod, "load_state", return_value={}):
            payload = export_mod.build_export_payload()
        assert payload["default_agent"] == "CODING_AGENT_CLAUDE_CODE"


class TestExportCommandStdout:
    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_emits_valid_json_with_single_trailing_newline(self, capsys):
        with _with_config(FULL_RAW_CONFIG):
            export_mod.export_command()
        captured = capsys.readouterr()
        out = captured.out
        assert out.endswith("}\n")
        assert not out.endswith("}\n\n")
        json.loads(out)
        assert captured.err == ""

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_stdout_has_no_rich_or_human_output(self, capsys):
        with _with_config(FULL_RAW_CONFIG):
            export_mod.export_command()
        out = capsys.readouterr().out
        assert _ANSI_RE.search(out) is None
        with _with_config(FULL_RAW_CONFIG):
            payload = export_mod.build_export_payload()
        assert json.loads(out) == payload


class TestExportCommandFile:
    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_file_bytes_identical_to_stdout_and_stdout_empty(self, capsys, tmp_path):
        with _with_config(FULL_RAW_CONFIG):
            export_mod.export_command()
        stdout_bytes = capsys.readouterr().out

        dest = tmp_path / "config.json"
        with _with_config(FULL_RAW_CONFIG):
            export_mod.export_command(file_path=str(dest))
        captured = capsys.readouterr()
        assert captured.out == ""
        assert dest.read_text(encoding="utf-8") == stdout_bytes

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_expands_user_home_in_output_path(self, capsys, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        with _with_config(FULL_RAW_CONFIG):
            export_mod.export_command(file_path="~/config.json")
        capsys.readouterr()
        assert (tmp_path / "config.json").exists()

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_replaces_existing_destination(self, tmp_path):
        dest = tmp_path / "config.json"
        dest.write_text("stale contents", encoding="utf-8")
        with _with_config(FULL_RAW_CONFIG):
            export_mod.export_command(file_path=str(dest))
        assert json.loads(dest.read_text(encoding="utf-8"))["default_agent"] == (
            "CODING_AGENT_CLAUDE_CODE"
        )

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_invalid_config_leaves_existing_destination_unchanged(self, tmp_path):
        dest = tmp_path / "config.json"
        dest.write_text("original", encoding="utf-8")
        with _with_config(INVALID_RAW_CONFIG):
            with pytest.raises(RuntimeError):
                export_mod.export_command(file_path=str(dest))
        assert dest.read_text(encoding="utf-8") == "original"

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_invalid_config_does_not_create_destination(self, tmp_path):
        dest = tmp_path / "config.json"
        with _with_config(INVALID_RAW_CONFIG):
            with pytest.raises(RuntimeError):
                export_mod.export_command(file_path=str(dest))
        assert not dest.exists()

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_missing_parent_directory_fails_without_creating_it(self, tmp_path):
        missing_parent = tmp_path / "nope"
        dest = missing_parent / "config.json"
        with _with_config(FULL_RAW_CONFIG):
            with pytest.raises(RuntimeError, match="parent directory does not exist"):
                export_mod.export_command(file_path=str(dest))
        assert not missing_parent.exists()

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_write_failure_is_actionable_and_leaves_no_temp_file(self, tmp_path):
        dest = tmp_path / "adir"
        dest.mkdir()
        with _with_config(FULL_RAW_CONFIG):
            with pytest.raises(RuntimeError, match="Failed to write"):
                export_mod.export_command(file_path=str(dest))
        leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith(".ucode-export-")]
        assert leftovers == []


class TestNoAuthOrAdmin:
    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_no_admin_or_token_lookup_occurs(self, capsys):
        with (
            _with_config(FULL_RAW_CONFIG),
            patch("ucode.databricks.is_workspace_admin") as admin,
            patch("ucode.databricks.get_databricks_token") as token,
        ):
            export_mod.export_command()
        capsys.readouterr()
        admin.assert_not_called()
        token.assert_not_called()

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_admin_and_non_admin_produce_identical_output(self, capsys):
        outputs = []
        for admin_value in (True, False):
            with (
                _with_config(FULL_RAW_CONFIG),
                patch("ucode.databricks.is_workspace_admin", MagicMock(return_value=admin_value)),
            ):
                export_mod.export_command()
            outputs.append(capsys.readouterr().out)
        assert outputs[0] == outputs[1]


class TestExportCLI:
    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_help_documents_command_and_flags(self):
        top = runner.invoke(app, ["--help"])
        assert top.exit_code == 0
        assert "export" in _ANSI_RE.sub("", top.output)

        result = runner.invoke(app, ["export", "--help"])
        assert result.exit_code == 0
        cleaned = _ANSI_RE.sub("", result.output)
        assert "--file" in cleaned
        assert "-f" in cleaned

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_long_and_short_file_flags_both_write_the_file(self, tmp_path):
        for flag in ("--file", "-f"):
            dest = tmp_path / f"cfg{flag.strip('-')}.json"
            with _with_config(FULL_RAW_CONFIG):
                result = runner.invoke(app, ["export", flag, str(dest)])
            assert result.exit_code == 0
            assert json.loads(dest.read_text(encoding="utf-8"))["default_agent"] == (
                "CODING_AGENT_CLAUDE_CODE"
            )

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_no_config_exits_nonzero(self):
        with (
            patch.object(export_mod, "load_state", return_value={}),
            patch.object(export_mod, "load_managed_configuration", return_value=None),
        ):
            result = runner.invoke(app, ["export"])
        assert result.exit_code == 1
