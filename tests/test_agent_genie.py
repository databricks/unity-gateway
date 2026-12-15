"""Genie profile and MCP configuration preserves other native settings."""

import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ucode.agents import genie
from ucode.cli import app


@pytest.fixture
def genie_home(monkeypatch, tmp_path):
    home = tmp_path / "genie"
    home.mkdir()
    monkeypatch.setenv("GENIE_HOME", str(home))
    monkeypatch.setattr(genie, "PROFILE_STATE_PATH", tmp_path / "state" / "genie.json")
    return home


def test_profile_reconfigure_and_revert_preserve_unrelated_config(genie_home):
    path = genie_home / "config.toml"
    path.write_text('databricks_profile = "old"\n[features]\nfoo = true\n')
    genie.configure_profile("first")
    genie.configure_profile("second")
    assert tomllib.loads(path.read_text())["databricks_profile"] == "second"
    genie.revert_profile()
    result = tomllib.loads(path.read_text())
    assert result["databricks_profile"] == "old"
    assert result["features"]["foo"] is True


def test_revert_keeps_profile_edited_by_user(genie_home):
    genie.configure_profile("ug")
    path = genie_home / "config.toml"
    path.write_text('databricks_profile = "user"\n')
    genie.revert_profile()
    assert tomllib.loads(path.read_text())["databricks_profile"] == "user"


def test_reconfigure_restores_latest_user_profile_on_revert(genie_home):
    genie.configure_profile("first")
    path = genie_home / "config.toml"
    path.write_text('databricks_profile = "user"\n')
    genie.configure_profile("second")
    genie.revert_profile()
    assert tomllib.loads(path.read_text())["databricks_profile"] == "user"


def test_mcp_changes_preserve_profile_and_foreign_servers(genie_home):
    path = genie_home / "config.toml"
    path.write_text('databricks_profile = "work"\n[mcp_servers.foreign]\ncommand = "existing"\n')
    genie.write_user_mcp_servers({"ug": genie.build_mcp_server_entry(["ug", "mcp-proxy"])}, set())
    config = tomllib.loads(path.read_text())
    assert config["mcp_servers"]["ug"] == {"command": "ug", "args": ["mcp-proxy"]}
    genie.write_user_mcp_servers({}, {"ug"})
    config = tomllib.loads(path.read_text())
    assert config["databricks_profile"] == "work"
    assert config["mcp_servers"] == {"foreign": {"command": "existing"}}


def test_downloaded_skill_sync_preserves_native_skills(monkeypatch, tmp_path, genie_home):
    from ucode import config_io, skills_download, skills_state

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(config_io, "APP_DIR", tmp_path / "state")
    genie.configure_profile("work")
    source = tmp_path / ".agents/skills/managed"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("downloaded")
    foreign = genie_home / "skills" / "foreign"
    foreign.mkdir(parents=True)
    (foreign / "SKILL.md").write_text("authored")
    workspace = "https://example.databricks.com"
    skills_state.record_downloads(
        [
            skills_state.SkillInstall(
                fqn="main.default.managed",
                bundle_name="managed",
                workspace=workspace,
                scope="user",
                base=str(tmp_path),
                dirs=(str(source),),
            )
        ]
    )
    skills_download.sync_genie_downloaded_skills({"workspace": workspace})
    copied = genie_home / "skills/managed"
    assert (copied / "SKILL.md").read_text() == "downloaded"
    assert (foreign / "SKILL.md").read_text() == "authored"
    skills_state.remove_downloads(skills_state.list_downloaded())
    assert not copied.exists()
    assert (foreign / "SKILL.md").read_text() == "authored"


def test_genie_skill_roots_only_for_managed_home(monkeypatch, tmp_path, genie_home):
    from ucode.skills_download import skill_dir_roots

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert genie_home / "skills" not in skill_dir_roots(None)
    genie.configure_profile("work")
    assert genie_home / "skills" in skill_dir_roots(None)
    assert genie_home / "skills" not in skill_dir_roots(str(tmp_path))


def test_genie_skill_roots_skip_unreadable_profile_backup(monkeypatch, tmp_path, genie_home):
    from ucode.skills_download import skill_dir_roots

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    genie.PROFILE_STATE_PATH.parent.mkdir(parents=True)
    genie.PROFILE_STATE_PATH.write_text("{not json", encoding="utf-8")
    assert genie_home / "skills" not in skill_dir_roots(None)


def test_removing_absent_mcp_server_leaves_config_untouched(genie_home):
    assert genie.write_user_mcp_servers({}, {"workspace-data"}) == set()
    assert not genie.config_path().exists()


def test_sync_keeps_foreign_skill_with_same_name(monkeypatch, tmp_path, genie_home):
    from ucode import config_io, skills_download, skills_state

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(config_io, "APP_DIR", tmp_path / "state")
    genie.configure_profile("work")
    source = tmp_path / ".agents/skills/shared"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("downloaded")
    target = genie_home / "skills/shared"
    target.mkdir(parents=True)
    (target / "SKILL.md").write_text("authored")
    workspace = "https://example.databricks.com"
    skills_state.record_downloads(
        [
            skills_state.SkillInstall(
                fqn="main.default.shared",
                bundle_name="shared",
                workspace=workspace,
                scope="user",
                base=str(tmp_path),
                dirs=(str(source),),
            )
        ]
    )
    skills_download.sync_genie_downloaded_skills({"workspace": workspace})
    skills_state.remove_downloads(skills_state.list_downloaded())
    assert (target / "SKILL.md").read_text() == "authored"


def test_genie_rejects_mismatched_saved_profile(monkeypatch, genie_home):
    (genie_home / "config.toml").write_text('databricks_profile = "other"\n')
    monkeypatch.setattr("ucode.cli.shutil.which", lambda name: "/bin/genie")
    monkeypatch.setattr("ucode.cli.load_state", lambda: {"profile": "work"})
    result = CliRunner().invoke(app, ["genie"])
    assert result.exit_code == 1
    assert "configure --agents genie" in result.output


def test_profile_must_match_workspace_id(monkeypatch):
    monkeypatch.setattr(
        genie,
        "list_profile_entries",
        lambda **kwargs: [
            {"name": "work", "host": "https://shared.example.com", "workspace_id": "2"}
        ],
    )
    with pytest.raises(RuntimeError, match="does not match"):
        genie.validate_workspace_profile(
            {"workspace": "https://shared.example.com", "workspace_id": "1", "profile": "work"}
        )


@pytest.mark.parametrize("scope", [[], ["--user"], ["--global"]])
def test_configure_genie_profile_by_scope(monkeypatch, genie_home, scope):
    state = {"workspace": "https://example.databricks.com", "profile": "work"}
    monkeypatch.setattr("ucode.cli.load_state", lambda: state)
    monkeypatch.setattr("ucode.cli.save_state", lambda value: None)
    monkeypatch.setattr("ucode.cli.install_databricks_cli", lambda: None)
    monkeypatch.setattr(
        "ucode.cli._parse_profile_option", lambda *args, **kwargs: [(state["workspace"], "work")]
    )
    monkeypatch.setattr(
        "ucode.cli._configure_shared_workspace_states", lambda *args, **kwargs: [state]
    )
    monkeypatch.setattr("ucode.cli._restore_mcp_after_workspace_switch", lambda *args: None)
    monkeypatch.setattr("ucode.cli._refresh_configured_policy", lambda *args: (None, False))
    monkeypatch.setattr("ucode.cli.refuse_user_scope_over_managed_config", lambda *args: None)
    monkeypatch.setattr("ucode.cli._configure_managed_mcp_servers", lambda *args, **kwargs: [])
    monkeypatch.setattr("ucode.cli._configure_managed_skills", lambda *args: True)
    monkeypatch.setattr(
        genie,
        "list_profile_entries",
        lambda **kwargs: [
            {"name": "work", "host": state["workspace"], "auth_type": "databricks-cli"}
        ],
    )
    monkeypatch.setattr("ucode.cli._configure_global_from_agent_config", lambda **kwargs: None)
    monkeypatch.setattr("ucode.cli.save_config_scope", lambda *args: None)
    result = CliRunner().invoke(
        app, ["configure", *scope, "--agents", "genie", "--profile", "work"]
    )
    assert result.exit_code == 0, result.output
    path = genie_home / "config.toml"
    if scope == ["--global"]:
        assert not path.exists()
    else:
        assert tomllib.loads(path.read_text())["databricks_profile"] == "work"
