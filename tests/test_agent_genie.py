"""Genie MCP and skill setup preserves other native settings."""

import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from ucode.agents import genie
from ucode.cli import app


@pytest.fixture
def genie_home(monkeypatch, tmp_path):
    home = tmp_path / "genie"
    home.mkdir()
    monkeypatch.setenv("GENIE_HOME", str(home))
    monkeypatch.setattr(genie, "SETUP_STATE_PATH", tmp_path / "state" / "genie.json")
    return home


def test_setup_and_revert_preserve_genie_workspace(genie_home):
    path = genie_home / "config.toml"
    original = '[workspaces]\ndefault_workspace_profile = "user"\n'
    path.write_text(original)
    genie.register_setup()
    genie.register_setup()
    genie.revert_setup()
    assert path.read_text() == original


def test_mcp_changes_preserve_profile_and_foreign_servers(genie_home):
    path = genie_home / "config.toml"
    path.write_text(
        '[workspaces]\ndefault_workspace_profile = "work"\n[mcp_servers.foreign]\ncommand = "existing"\n'
    )
    genie.write_user_mcp_servers({"ug": genie.build_mcp_server_entry(["ug", "mcp-proxy"])}, set())
    config = tomllib.loads(path.read_text())
    assert config["mcp_servers"]["ug"] == {"command": "ug", "args": ["mcp-proxy"]}
    genie.write_user_mcp_servers({}, {"ug"})
    config = tomllib.loads(path.read_text())
    assert config["workspaces"]["default_workspace_profile"] == "work"
    assert config["mcp_servers"] == {"foreign": {"command": "existing"}}


def test_downloaded_skill_sync_preserves_native_skills(monkeypatch, tmp_path, genie_home):
    from ucode import config_io, skills_download, skills_state

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(config_io, "APP_DIR", tmp_path / "state")
    genie.register_setup()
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
    genie.register_setup()
    assert genie_home / "skills" in skill_dir_roots(None)
    assert genie_home / "skills" not in skill_dir_roots(str(tmp_path))


def test_genie_skill_roots_skip_unreadable_profile_backup(monkeypatch, tmp_path, genie_home):
    from ucode.skills_download import skill_dir_roots

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    genie.SETUP_STATE_PATH.parent.mkdir(parents=True)
    genie.SETUP_STATE_PATH.write_text("{not json", encoding="utf-8")
    assert genie_home / "skills" not in skill_dir_roots(None)


def test_removing_absent_mcp_server_leaves_config_untouched(genie_home):
    assert genie.write_user_mcp_servers({}, {"workspace-data"}) == set()
    assert not genie.config_path().exists()


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_official_installer_by_platform(monkeypatch, platform):
    monkeypatch.setattr(genie, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(genie.shutil, "which", lambda name: f"/bin/{name}")

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return b"official installer"

    urls = []
    monkeypatch.setattr(
        genie.urllib.request, "urlopen", lambda url, **kwargs: urls.append(url) or Response()
    )
    commands = []

    def run(argv, **kwargs):
        path = Path(argv[-1])
        assert path.read_bytes() == b"official installer"
        commands.append(argv)

    monkeypatch.setattr(genie.subprocess_cross_os, "run", run)
    genie.install_binary()
    if platform == "win32":
        assert urls[0].endswith("/install.ps1")
        assert "-File" in commands[0]
    else:
        assert urls[0].endswith("/install.sh")
        assert commands[0][0].endswith("bash")


def test_revert_removes_owned_mcp_in_previous_genie_home(monkeypatch, genie_home, tmp_path):
    first = genie_home / "config.toml"
    genie.register_setup()
    genie.write_user_mcp_servers(
        {"workspace-data": {"command": "ug", "args": ["mcp-proxy"]}}, set()
    )
    second = tmp_path / "other-genie"
    second.mkdir()
    monkeypatch.setenv("GENIE_HOME", str(second))
    genie.register_setup()
    genie.revert_setup()
    assert "workspace-data" not in tomllib.loads(first.read_text()).get("mcp_servers", {})
    assert not genie.SETUP_STATE_PATH.exists()


def test_revert_preserves_edited_mcp_in_previous_genie_home(monkeypatch, genie_home, tmp_path):
    first = genie_home / "config.toml"
    genie.register_setup()
    genie.write_user_mcp_servers(
        {"workspace-data": {"command": "ug", "args": ["mcp-proxy"]}}, set()
    )
    first.write_text('[mcp_servers.workspace-data]\ncommand = "user-command"\n')
    other = tmp_path / "other-genie"
    other.mkdir()
    monkeypatch.setenv("GENIE_HOME", str(other))
    genie.revert_setup()
    assert (
        tomllib.loads(first.read_text())["mcp_servers"]["workspace-data"]["command"]
        == "user-command"
    )


def test_managed_mcp_configures_genie_without_binary(monkeypatch, genie_home):
    from ucode import mcp

    workspace = "https://example.databricks.com"
    state = {"workspace": workspace, "profile": "work", "mcp_clients": ["genie"]}
    monkeypatch.setattr(mcp, "load_state", lambda: state)
    monkeypatch.setattr(mcp, "save_state", lambda value: None)
    monkeypatch.setattr(mcp, "available_mcp_clients", lambda: [])
    monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        mcp,
        "_resolve_managed_mcp_servers",
        lambda selector, host, profile, clients: [
            {"name": "workspace-data", "url": f"{host}/mcp", "clients": clients}
        ],
    )
    genie.register_setup()
    mcp.reconcile_managed_mcp_servers({"mcp_servers": {"enabled": True}}, {"genie"})
    config = tomllib.loads((genie_home / "config.toml").read_text())
    assert "workspace-data" in config["mcp_servers"]


@pytest.mark.parametrize("scope", ["default", "user", "global"])
@pytest.mark.parametrize("previously_registered", [False, True])
def test_managed_genie_one_uses_native_genie_only(
    monkeypatch, genie_home, scope, previously_registered
):
    from ucode import mcp

    workspace = "https://example.databricks.com"
    native_name = "system.ai.genie_one_mcp"
    native_entry = native_name.replace(".", "-")
    state = {"workspace": workspace, "profile": "work", "mcp_clients": ["genie", "cursor"]}
    servers = mcp._named_mcp_server_entries(
        [native_name, "system.ai.github", "main.team.genie_one_mcp"],
        workspace,
        ["genie", "cursor"],
    )
    if previously_registered:
        state["managed_mcp_servers"] = servers
        genie.write_user_mcp_servers({native_entry: {"command": "ug", "args": []}}, set())
    original = genie.config_path().read_text() if genie.config_path().exists() else None
    monkeypatch.setattr(mcp, "load_state", lambda: state)
    monkeypatch.setattr(mcp, "save_state", lambda value: None)
    monkeypatch.setattr(mcp, "available_mcp_clients", lambda: ["genie", "cursor"])
    monkeypatch.setattr(
        mcp, "setup_mcp_clients", lambda *args, **kwargs: (workspace, "work", ["genie", "cursor"])
    )
    monkeypatch.setattr(mcp, "_resolve_managed_mcp_servers", lambda *args: servers)
    monkeypatch.setattr(mcp, "_managed_connection_login_requirements", lambda *args: {})
    monkeypatch.setattr(mcp, "machine_wide_only", lambda: scope == "global")
    # Observe the other client without requiring its native executable or user config.
    cursor_entries = []
    monkeypatch.setattr(
        mcp.cursor,
        "write_user_mcp_servers",
        lambda add, remove: cursor_entries.append(add) or set(),
    )

    mcp.reconcile_managed_mcp_servers(
        {"mcp_servers": {"sources": ["system.ai.*"]}}, {"genie", "cursor"}
    )

    if scope == "global":
        assert (
            genie.config_path().read_text() if genie.config_path().exists() else None
        ) == original
        assert not cursor_entries
    else:
        config = tomllib.loads(genie.config_path().read_text())
        assert native_entry not in config["mcp_servers"]
        assert "system-ai-github" in config["mcp_servers"]
        assert "main-team-genie_one_mcp" in config["mcp_servers"]
        assert native_entry in cursor_entries[0]


def test_sync_keeps_foreign_skill_with_same_name(monkeypatch, tmp_path, genie_home):
    from ucode import config_io, skills_download, skills_state
    from ucode.skills_api import SkillRef

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(config_io, "APP_DIR", tmp_path / "state")
    genie.register_setup()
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
    record = skills_state.list_downloaded()[0]
    ref = SkillRef("main", "default", "shared", "shared")
    monkeypatch.setattr(
        skills_download,
        "_fetch_bundles",
        lambda *args, **kwargs: {ref.fqn: ({"SKILL.md": b"updated"}, None)},
    )
    assert (
        skills_download._update_stale_skills(workspace, "token", [(record, ref)], float("inf")) == 1
    )
    assert (source / "SKILL.md").read_text() == "updated"
    assert (target / "SKILL.md").read_text() == "authored"
    skills_state.remove_downloads(skills_state.list_downloaded())
    assert (target / "SKILL.md").read_text() == "authored"


def test_genie_launch_preserves_its_own_workspace(monkeypatch, genie_home):
    path = genie_home / "config.toml"
    original = '[workspaces]\ndefault_workspace_profile = "other"\n'
    path.write_text(original)
    monkeypatch.setattr("ucode.cli.shutil.which", lambda name: "/bin/genie")
    monkeypatch.setattr(
        "ucode.cli.load_state",
        lambda: {"profile": "work", "workspace": "https://w", "mcp_clients": ["genie"]},
    )
    calls = []
    monkeypatch.setattr("ucode.launcher.exec_or_spawn", calls.append)
    result = CliRunner().invoke(app, ["genie"])
    assert result.exit_code == 0, result.output
    assert calls == [["genie"]]
    assert path.read_text() == original
    assert "Genie selects its own workspace" in result.output


@pytest.mark.parametrize("scope", [[], ["--user"], ["--global"]])
def test_configure_genie_by_scope(monkeypatch, genie_home, scope):
    state = {"workspace": "https://example.databricks.com", "profile": "work"}
    # The workspace publishes a config whose Claude native settings user scope cannot apply; a
    # Genie-only run must warn about it without naming an agent it never configured.
    manifest = {"enabled_agents": {"claude": {"agent_native_settings": {"env": {"X": "1"}}}}}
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
    monkeypatch.setattr("ucode.cli._refresh_configured_policy", lambda *args: (manifest, False))
    monkeypatch.setattr("ucode.cli._configure_managed_mcp_servers", lambda *args, **kwargs: [])
    monkeypatch.setattr("ucode.cli._configure_managed_skills", lambda *args: True)
    monkeypatch.setattr("ucode.cli._configure_global_from_agent_config", lambda **kwargs: None)
    monkeypatch.setattr("ucode.cli.save_config_scope", lambda *args: None)
    result = CliRunner().invoke(
        app, ["configure", *scope, "--agents", "genie", "--profile", "work"]
    )
    assert result.exit_code == 0, result.output
    output = " ".join(result.output.split())
    if scope == ["--user"]:
        assert "applying the managed config published by https://example.databricks.com" in output
        assert "admin native settings" not in output
    else:
        assert "applying the managed config" not in output
    if scope == ["--global"]:
        assert not genie.SETUP_STATE_PATH.exists()
    else:
        assert genie.setup_managed()
        assert not (genie_home / "config.toml").exists()


def test_user_scope_genie_only_run_ignores_enabled_agents_managed_files(
    monkeypatch, genie_home, tmp_path
):
    """Genie-only `--user` setup names no model agent, so an enabled agent's managed file is neither
    refused over nor written.

    The Genie-only run syncs the config's MCP servers for Genie alone and its skills, which live in
    per-user folders, so it proceeds best effort while Claude's managed settings exist.
    """
    state = {"workspace": "https://example.databricks.com", "profile": "work"}
    manifest = {"enabled_agents": {"claude": {}}}
    claude_managed = tmp_path / "managed-settings.json"
    claude_managed.write_text("{}", encoding="utf-8")
    mcp_calls: list[dict] = []
    monkeypatch.setattr("ucode.agents.claude.managed_settings_path", lambda: claude_managed)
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
    monkeypatch.setattr("ucode.cli._refresh_configured_policy", lambda *args: (manifest, False))
    monkeypatch.setattr(
        "ucode.cli._configure_managed_mcp_servers",
        lambda *args, **kwargs: mcp_calls.append(kwargs) or [],
    )
    monkeypatch.setattr("ucode.cli._configure_managed_skills", lambda *args: True)
    monkeypatch.setattr("ucode.cli._configure_global_from_agent_config", lambda **kwargs: None)
    monkeypatch.setattr("ucode.cli.save_config_scope", lambda *args: None)
    result = CliRunner().invoke(
        app, ["configure", "--user", "--agents", "genie", "--profile", "work"]
    )
    assert result.exit_code == 0, result.output
    assert genie.setup_managed()
    assert mcp_calls == [{"extra_agents": {"genie"}, "selected_agents": set()}]


def test_user_scope_refused_genie_run_leaves_genie_unregistered(monkeypatch, genie_home, tmp_path):
    """A refused `--user` run that includes Genie must not register Genie first.

    Claude and Codex are enabled and Codex's own managed file exists, so `--agents codex,genie`
    refuses before the Genie registration, leaving nothing behind.
    """
    state = {"workspace": "https://example.databricks.com", "profile": "work", "mcp_clients": []}
    manifest = {"enabled_agents": {"claude": {}, "codex": {}}}
    claude_managed = tmp_path / "managed-settings.json"
    claude_managed.write_text("{}", encoding="utf-8")
    codex_managed = tmp_path / "managed_config.toml"
    codex_managed.write_text("x", encoding="utf-8")
    saved: list[dict] = []
    monkeypatch.setattr("ucode.agents.claude.managed_settings_path", lambda: claude_managed)
    monkeypatch.setattr("ucode.agents.codex.codex_managed_config_path", lambda: codex_managed)
    monkeypatch.setattr("ucode.cli.load_state", lambda: state)
    monkeypatch.setattr("ucode.cli.save_state", lambda value: saved.append(value))
    monkeypatch.setattr("ucode.cli.install_databricks_cli", lambda: None)
    monkeypatch.setattr(
        "ucode.cli._parse_profile_option", lambda *args, **kwargs: [(state["workspace"], "work")]
    )
    monkeypatch.setattr(
        "ucode.cli._configure_shared_workspace_states", lambda *args, **kwargs: [state]
    )
    monkeypatch.setattr("ucode.cli._restore_mcp_after_workspace_switch", lambda *args: None)
    monkeypatch.setattr("ucode.cli._refresh_configured_policy", lambda *args: (manifest, False))
    monkeypatch.setattr("ucode.cli.check_gateway_endpoint", lambda *args, **kwargs: True)
    monkeypatch.setattr("ucode.cli.install_tool_binary", lambda *args, **kwargs: True)
    monkeypatch.setattr("ucode.cli.configure_selected_tools", lambda state, tools, **kw: state)
    monkeypatch.setattr("ucode.cli._configure_global_from_agent_config", lambda **kwargs: None)
    monkeypatch.setattr("ucode.cli.save_config_scope", lambda *args: None)
    result = CliRunner().invoke(
        app, ["configure", "--user", "--agents", "codex,genie", "--profile", "work"]
    )
    output = " ".join(result.output.split())
    assert result.exit_code == 1
    assert "managed settings exist" in output
    assert not genie.SETUP_STATE_PATH.exists()
    assert all("genie" not in (saved_state.get("mcp_clients") or []) for saved_state in saved)


@pytest.mark.parametrize("selection", [["--agent", "genie"], ["--agents", "claude,genie"]])
def test_pat_is_rejected_before_setup(monkeypatch, selection):
    monkeypatch.setattr(
        "ucode.cli.install_databricks_cli", lambda: pytest.fail("must not install dependencies")
    )
    monkeypatch.setattr("ucode.cli.save_state", lambda state: pytest.fail("must not save state"))
    result = CliRunner().invoke(app, ["configure", *selection, "--use-pat", "--profile", "p"])
    assert result.exit_code == 1
    assert "--use-pat" in result.output
