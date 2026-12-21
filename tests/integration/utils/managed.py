"""Shared fixture loading and stub injection for managed-config integration suites.

Checked-in CodingAgentConfig JSON fixtures plus the ``UCODE_MANAGED_CONFIG_STUB`` env mechanics.
The configure invocation, launch, and assertions stay visible in each test (tests/AGENTS.md), and
this module imports nothing from the ``ucode`` application package (tests/test_integration_contract.py
enforces that boundary).
"""

import os
import sys
from pathlib import Path

MANAGED_CONFIGS_PATH = "/api/ai-gateway/v2/coding-agent-configs"
# One JSON CodingAgentConfig per scenario, in the GET shape `ug configure --file` will accept.
MANAGED_CONFIG_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "managed_config"

if sys.platform == "win32":
    CLAUDE_MANAGED_SETTINGS_PATH = (
        Path(
            os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles") or r"C:\Program Files"
        )
        / "ClaudeCode"
        / "managed-settings.json"
    )
    UNITY_GATEWAY_POLICY_PATH = (
        Path(os.environ.get("PROGRAMDATA", "").strip() or r"C:\ProgramData")
        / "UnityGateway"
        / "managed-settings.json"
    )
elif sys.platform == "darwin":
    CLAUDE_MANAGED_SETTINGS_PATH = Path(
        "/Library/Application Support/ClaudeCode/managed-settings.json"
    )
    UNITY_GATEWAY_POLICY_PATH = Path("/etc/unitygateway/managed-settings.json")
else:
    CLAUDE_MANAGED_SETTINGS_PATH = Path("/etc/claude-code/managed-settings.json")
    UNITY_GATEWAY_POLICY_PATH = Path("/etc/unitygateway/managed-settings.json")


def use_managed_config_fixture(session, name: str) -> Path:
    """Point ``UCODE_MANAGED_CONFIG_STUB`` at a checked-in fixture for this session."""
    path = MANAGED_CONFIG_FIXTURES / f"{name}.json"
    assert path.is_file(), f"missing managed-config fixture {path}"
    session.env["UCODE_MANAGED_CONFIG_STUB"] = str(path)
    return path


def assert_codex_picker_models(session, expected: list[str], label: str) -> None:
    # Desktop first: starting ug codex can populate user settings on an MDM-configured machine.
    args = ["app-server", "--listen", "stdio://"]
    desktop = session.codex_model_ids(args, f"{label}-desktop", binary=session.which("codex"))
    assert desktop == expected, (desktop, expected)
    cli = session.codex_model_ids(args, f"{label}-cli")
    assert cli == expected, (cli, expected)


def assert_no_managed_config(payload: object) -> None:
    """Validate the real List response before claiming unmanaged-workspace coverage."""
    configs = payload.get("coding_agent_configs", []) if isinstance(payload, dict) else payload
    assert isinstance(configs, list) and all(isinstance(config, dict) for config in configs), (
        "Invalid CodingAgentConfig listing; cannot establish an unmanaged workspace"
    )
    names = [config.get("name", "<unnamed>") for config in configs]
    assert not configs, (
        "Unmanaged discovery requires a workspace with no CodingAgentConfig; "
        f"the selected workspace publishes {names}. Use an unmanaged workspace for these "
        "cases. The suite will not remove or bypass shared admin configuration."
    )


def is_managed_config_control_plane_cache(home: Path, path: Path) -> bool:
    """Whether ``path`` is ug's workspace-policy state, not agent-owned configuration.

    That is the installed policy and its refresh stamps, or, where the machine cannot hold the
    installed policy (UG_SKIP_OS_SETTINGS), the per-user cache of the fetched policy. The installed
    policy lives under ProgramData on Windows, read from the environment like the other Windows
    policy paths.
    """
    return path in (
        home / ".ucode" / "refresh_ts.json",
        home / ".ucode" / "managed-config.json",
        UNITY_GATEWAY_POLICY_PATH,
    )


def codex_state_and_agent_files(session):
    paths = []
    for directory in (session.home / ".ucode", session.home / ".codex"):
        if directory.exists():
            paths.extend(path for path in directory.rglob("*") if path.is_file())
    return {
        str(path.relative_to(session.home)): path.read_bytes()
        for path in paths
        if path.is_file()
        # A fresh launch must retrieve and cache the control-plane input before it can reject an
        # override. Exclude that expected cache and Codex's disposable arg0 executable links,
        # which even a version check recreates; persistent agent-owned files stay compared.
        and not is_managed_config_control_plane_cache(session.home, path)
        and not any(
            path.is_relative_to(session.home / ".codex" / "tmp" / name)
            for name in ("arg0", "arg0-linux")
        )
    }


def use_smart_routing_fixture(
    session, agent: str, workspace: str, *, smart_routing: bool = True
) -> Path:
    """Select the checked-in scenario input shared by both configured CI workspaces.

    ``smart_routing=False`` selects the same models without ``smart_routing.enabled``.
    """
    if agent not in ("claude", "codex"):
        raise AssertionError(f"No routing fixture for {agent}")
    name = f"{agent}_smart_routing"
    return use_managed_config_fixture(session, name if smart_routing else f"{name}_off")
