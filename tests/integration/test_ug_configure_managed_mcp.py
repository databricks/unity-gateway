"""Managed-config CUJ: admin MCP servers reach the agent, additive to the developer's own servers.

The admin CodingAgentConfig is a checked-in JSON fixture injected via UCODE_MANAGED_CONFIG_STUB so
the real configure path can be driven against an MCP list; only the config INPUT is stubbed (auth,
the config writers, the OS-managed reconcile, and the agent binary stay real). See
tests/AGENTS.md rule 4.

An interactive `ug configure` (a PTY, so ug performs its sudo OS-managed reconcile) writes the
managed servers into Codex's `[mcp_servers]` in managed_config.toml, additive to and separate from
the developer's own ~/.codex/config.toml servers. A non-interactive configure has no sudo reconcile,
so it falls back to the user-scope registration, which the real /mcp view still lists. Claude's
`managedMcpServers` path is covered by unit tests; its integration coverage needs the managed
workspace to publish the `claude-code` OAuth client, which E2E_ADMIN_WORKSPACE does not.
"""

import os
import shutil
import tomllib
from pathlib import Path

import pytest
from utils.harness import UserSession
from utils.managed import assert_codex_picker_models, use_managed_config_fixture
from utils.terminal import AgentTerminal, ConfigureTerminal

# The fixtures list `system.ai.github`, a real MCP service on the managed workspace.
CODEX_MANAGED_CONFIG_PATH = "/etc/codex/managed_config.toml"
CODEX_SYSTEM_CONFIG_PATH = "/etc/codex/config.toml"


@pytest.mark.managed_fixture
@pytest.mark.claude
def test_managed_fixture_claude_mcp_lists_configured_server(live_session, workspace):
    """Scenario: a non-interactive configure with a managed MCP server, then open Claude's /mcp.

    Expected: with no sudo reconcile available, ug registers the server at user scope and the real
    /mcp view lists it.
    """
    session = live_session
    use_managed_config_fixture(session, "claude_mcp")
    result = session.run("configure", "--workspace", workspace, "--skip-upgrade", timeout=240)
    assert "Select coding agents to configure:" not in result.stdout, result.stdout

    with AgentTerminal(session, "claude", [str(session.binary), "claude"], "managed-mcp") as tui:
        tui.boot()
        tui.send("/mcp", "type the /mcp command")
        tui.send("\r", "open the MCP list")
        tui.wait_for(
            lambda s: "github" in s.lower(),
            "the /mcp view to list the managed MCP server",
            timeout=60,
        )


@pytest.mark.managed_fixture
@pytest.mark.codex
def test_managed_fixture_codex_mcp_written_to_managed_file(live_session, workspace):
    """Scenario: an interactive configure with a managed MCP server writes Codex's managed file.

    Expected: the server lands in the `[mcp_servers]` table of the OS-managed config with its
    native HTTP URL and pinned Codex OAuth client, without a user-scope copy.
    """
    session = live_session
    use_managed_config_fixture(session, "codex_mcp")
    command = [str(session.binary), "configure", "--workspace", workspace, "--skip-upgrade"]
    with ConfigureTerminal(session, "codex", command, "managed-mcp-file-codex") as configure:
        configure.finish(timeout=300)

    managed = tomllib.loads(
        session.run(CODEX_MANAGED_CONFIG_PATH, binary=session.which("cat"), timeout=30).stdout
    )
    servers = managed.get("mcp_servers") or {}
    url = f"{workspace.rstrip('/')}/ai-gateway/mcp-services/system.ai.github"
    assert servers.get("system-ai-github") == {
        "url": url,
        "oauth_resource": url,
        "oauth": {"client_id": "https://chatgpt.com/oauth/codex/client.json"},
    }, servers

    personal_path = session.home / ".codex" / "config.toml"
    personal = tomllib.loads(personal_path.read_text()) if personal_path.exists() else {}
    personal_servers = personal.get("mcp_servers") or {}
    assert not any("github" in name.lower() for name in personal_servers), personal_servers


@pytest.mark.managed_fixture
@pytest.mark.codex
def test_managed_fixture_codex_global_mcp_in_system_config(live_session, workspace, shared_ug):
    """Scenario: `ug configure --global` with a published Codex MCP config writes `/etc/codex/config.toml`.

    Expected: the workspace MCP server is written to `/etc/codex/config.toml` (not user config),
    and bare `codex mcp list` lists it as enabled without any per-user `ug configure`.
    From a separate fresh home, Desktop's app-server and ug codex both list the configured model.
    """
    session = live_session
    sudo = shutil.which("sudo")
    assert sudo, "The --global managed MCP journey needs sudo."
    system_cfg_path = Path(CODEX_SYSTEM_CONFIG_PATH)
    marker_path = Path("/etc/unitygateway/agents-state.json")
    assert not system_cfg_path.exists(), f"{system_cfg_path} must not exist before the journey"
    assert not marker_path.exists(), f"{marker_path} must not exist before the journey"

    use_managed_config_fixture(session, "codex_mcp")
    session.binary = shared_ug
    session.env["PATH"] = os.pathsep.join([str(shared_ug.parent), session.env["PATH"]])
    revert = None
    try:
        session.run(
            "configure",
            "--global",
            "--agents",
            "codex",
            "--workspace",
            workspace,
            "--skip-upgrade",
            timeout=300,
        )

        system_cfg = tomllib.loads(system_cfg_path.read_text(encoding="utf-8"))
        servers = system_cfg.get("mcp_servers") or {}
        url = f"{workspace.rstrip('/')}/ai-gateway/mcp-services/system.ai.github"
        assert servers.get("system-ai-github") == {
            "url": url,
            "oauth_resource": url,
            "oauth": {"client_id": "https://chatgpt.com/oauth/codex/client.json"},
        }, servers

        personal_path = session.home / ".codex" / "config.toml"
        personal = tomllib.loads(personal_path.read_text()) if personal_path.exists() else {}
        personal_servers = personal.get("mcp_servers") or {}
        assert not any("github" in name.lower() for name in personal_servers), personal_servers

        assert Path(system_cfg["model_catalog_json"]).parent == system_cfg_path.parent
        employee_root = session.home.parent / "employee"
        employee = UserSession(
            employee_root, employee_root, shared_ug, session.artifacts / "employee"
        )
        employee.env["DATABRICKS_BEARER"] = session.env["DATABRICKS_BEARER"]
        (employee.home / ".codex").mkdir()
        assert_codex_picker_models(employee, ["system.ai.gpt-5-6-sol"], "mdm-first-launch")

        # `live_session` sets CODEX_HOME=$HOME/.codex, and `--global` writes no user files.
        (session.home / ".codex").mkdir(exist_ok=True)
        listed = session.run("mcp", "list", binary=session.which("codex"), timeout=60).stdout
        github_lines = [line for line in listed.splitlines() if "system-ai-github" in line]
        assert github_lines and any("enabled" in line.lower() for line in github_lines), listed
    finally:
        revert = session.run(
            "-n", str(shared_ug), "revert", binary=Path(sudo), timeout=120, ok=False
        )
        if revert.returncode != 0:
            for leftover in (
                str(marker_path),
                "/etc/unitygateway/managed-settings.json",
                "/etc/codex/requirements.toml",
                CODEX_SYSTEM_CONFIG_PATH,
                CODEX_MANAGED_CONFIG_PATH,
                "/etc/codex/ug-model-catalog.json",
            ):
                session.run("-n", "rm", "-f", leftover, binary=Path(sudo), timeout=30, ok=False)
    assert revert.returncode == 0, f"sudo ug revert failed:\n{revert.stdout}\n{revert.stderr}"
    assert not system_cfg_path.exists()
    assert not marker_path.exists()


@pytest.mark.managed_fixture
@pytest.mark.codex
def test_managed_fixture_codex_http_headers_in_managed_file(live_session, workspace):
    """Scenario: an interactive configure with managed http_headers writes them into the OS-managed file.

    Scope: managed-config content assertion in the same family as the MCP/skills/models
    managed_fixture tests — verifies the http_headers field flows from the injected
    CodingAgentConfig through `ug configure codex` into the OS-managed
    /etc/codex/managed_config.toml under [model_providers.Databricks.http_headers].

    Expected: after an interactive PTY configure, /etc/codex/managed_config.toml contains
    model_providers.Databricks.http_headers with the admin-specified header
    x-databricks-workspace = "eng-ml-inference", exactly as the injected managed config
    dictates.
    """
    session = live_session
    managed_header_key = "x-databricks-workspace"
    managed_header_value = "eng-ml-inference"
    use_managed_config_fixture(session, "codex_http_headers")
    command = [str(session.binary), "configure", "--workspace", workspace, "--skip-upgrade"]
    with ConfigureTerminal(session, "codex", command, "managed-http-headers-codex") as configure:
        configure.finish(timeout=300)

    managed = tomllib.loads(
        session.run(CODEX_MANAGED_CONFIG_PATH, binary=session.which("cat"), timeout=30).stdout
    )
    provider = (managed.get("model_providers") or {}).get("Databricks") or {}
    headers = provider.get("http_headers") or {}
    assert managed_header_key in headers, (
        f"Expected header {managed_header_key!r} in model_providers.Databricks.http_headers; "
        f"got: {headers!r}\nFull managed config: {managed!r}"
    )
    assert headers[managed_header_key] == managed_header_value, (
        f"Expected {managed_header_key!r} = {managed_header_value!r}, "
        f"got {headers[managed_header_key]!r}"
    )
