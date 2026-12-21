"""CUJ: MDM-style `ug configure --global --skip-installs` with and without the agents installed.

An MDM script provisions the settings before any agent is installed and again afterwards, so
the same command runs against a machine with no agents and a machine that has them. The
managed e2e workspace's checked-in `managed_workspace_default.json` CodingAgentConfig enables
Claude and Codex through UCODE_MANAGED_CONFIG_STUB. The managed CI lane pins and installs both
CLIs, so the first run hides them by removing their directories from the session PATH; the
second run restores the PATH, which is a machine where the agents were installed already.
"""

import json
import os
import shutil
import sys
import tomllib
from pathlib import Path

import pytest
from utils.managed import (
    CLAUDE_MANAGED_SETTINGS_PATH,
    UNITY_GATEWAY_POLICY_PATH,
    use_managed_config_fixture,
)

AGENTS = ("claude", "codex")
MANAGED_CODEX_MODEL = "system.ai.gpt-5-6-sol"
CLAUDE_MANAGED = CLAUDE_MANAGED_SETTINGS_PATH
CLAUDE_MOD_ROOT = CLAUDE_MANAGED.parent / "ucode-plugins"
CODEX_REQUIREMENTS = Path("/etc/codex/requirements.toml")
CODEX_CONFIG = Path("/etc/codex/config.toml")
CODEX_CATALOG = Path("/etc/codex/ug-model-catalog.json")
CODEX_LEGACY_MANAGED = Path("/etc/codex/managed_config.toml")
MDM_OS = "Mac" if sys.platform == "darwin" else "Linux"
UG_POLICY = UNITY_GATEWAY_POLICY_PATH
UG_MARKER = Path("/etc/unitygateway/agents-state.json")
MACHINE_FILES = (
    CLAUDE_MANAGED,
    CLAUDE_MOD_ROOT,
    CODEX_REQUIREMENTS,
    CODEX_CONFIG,
    CODEX_CATALOG,
    CODEX_LEGACY_MANAGED,
    UG_POLICY,
    UG_MARKER,
)


def _path_without(path: str, binaries: tuple[str, ...]) -> str:
    kept = [
        directory
        for directory in path.split(os.pathsep)
        if not any(shutil.which(binary, path=directory) for binary in binaries)
    ]
    assert not any(shutil.which(binary, path=os.pathsep.join(kept)) for binary in binaries)
    return os.pathsep.join(kept)


def _fingerprint(session, binary: str) -> dict:
    path = session.which(binary)
    return {
        "path": str(path),
        "version": session.run("--version", binary=path, timeout=60).stdout.strip(),
    }


def _configure_for_mdm(session, workspace) -> str:
    result = session.run(
        "configure",
        "--global",
        "--mdm",
        "--workspace",
        workspace,
        "--agents",
        "claude,codex",
        "--skip-installs",
        timeout=300,
    )
    return " ".join((result.stdout + result.stderr).split())


def _missing_warning(binary: str) -> str:
    return f"`{binary}` was not found and --skip-installs"


@pytest.mark.managed_fixture
@pytest.mark.claude
def test_ug_configure_global_skip_installs_without_and_with_agents(
    live_session, workspace, shared_ug
):
    """Scenario: run the MDM `ug configure --global --skip-installs` without, then with, the agents installed.

    Expected: with Claude and Codex absent the run exits 0, warns once per missing agent, installs
    nothing, and still writes the Claude and Codex machine-wide settings and the ug policy, which
    records `mdm_os`; only Codex's model catalog is left out, because it needs the Codex CLI. With
    both agents already installed the same command warns about neither, leaves each agent's binary
    path and version unchanged, and now builds the Codex model catalog.
    """
    session = live_session
    sudo = shutil.which("sudo")
    assert sudo, "The --global skip-installs journey needs sudo."
    for name in AGENTS:
        assert shutil.which(name, path=session.env["PATH"]), (
            f"{name} must be installed: this journey needs both agents, though a contract "
            "test allows one agent marker per case"
        )
    for path in MACHINE_FILES:
        assert not path.exists(), f"{path} must not exist before the journey"

    use_managed_config_fixture(session, "managed_workspace_default")
    session.binary = shared_ug
    installed_path = os.pathsep.join([str(shared_ug.parent), session.env["PATH"]])
    hidden_path = os.pathsep.join(
        [str(shared_ug.parent), _path_without(session.env["PATH"], AGENTS)]
    )
    before = {name: _fingerprint(session, name) for name in AGENTS}
    try:
        session.env["PATH"] = hidden_path
        output = _configure_for_mdm(session, workspace)
        for name in AGENTS:
            assert output.count(_missing_warning(name)) == 1, output
            assert shutil.which(name, path=hidden_path) is None
        assert "Installing" not in output and "Bootstrap" not in output, output
        assert "static model list isn't enforced" in output, output

        claude = json.loads(CLAUDE_MANAGED.read_text(encoding="utf-8"))
        assert claude["env"]["ANTHROPIC_BASE_URL"] == f"{workspace}/ai-gateway/anthropic", claude
        requirements = CODEX_REQUIREMENTS.read_text(encoding="utf-8")
        assert f"{workspace}/ai-gateway/codex/v1" in requirements, requirements
        assert "model_catalog_json" not in tomllib.loads(CODEX_CONFIG.read_text(encoding="utf-8"))
        assert not CODEX_CATALOG.exists()
        policy = json.loads(UG_POLICY.read_text(encoding="utf-8"))
        assert policy["workspace"].startswith(workspace), policy
        assert policy["mdm_os"] == MDM_OS, policy
        assert set(json.loads(UG_MARKER.read_text(encoding="utf-8"))["agents"]) == set(AGENTS)

        session.env["PATH"] = installed_path
        assert {name: _fingerprint(session, name) for name in AGENTS} == before
        output = _configure_for_mdm(session, workspace)
        assert "was not found" not in output, output
        assert "an administrator must update it" not in output, output
        assert "Installing" not in output and "Bootstrap" not in output, output
        assert "isn't enforced" not in output, output
        assert {name: _fingerprint(session, name) for name in AGENTS} == before

        claude = json.loads(CLAUDE_MANAGED.read_text(encoding="utf-8"))
        assert claude["env"]["ANTHROPIC_BASE_URL"] == f"{workspace}/ai-gateway/anthropic", claude
        catalog = json.loads(CODEX_CATALOG.read_text(encoding="utf-8"))
        listed = [m.get("slug") for m in catalog.get("models", []) if m.get("visibility") == "list"]
        assert listed == [MANAGED_CODEX_MODEL], catalog
        config = tomllib.loads(CODEX_CONFIG.read_text(encoding="utf-8"))
        assert config.get("model_catalog_json") == str(CODEX_CATALOG), config
    finally:
        revert = None
        try:
            revert = session.run(
                "-n", str(shared_ug), "revert", binary=Path(sudo), timeout=120, ok=False
            )
        finally:
            # A revert can time out, or exit 0 without removing the machine files.
            survivors = [path for path in MACHINE_FILES if path.exists()]
            for path in survivors:
                session.run("-n", "rm", "-rf", str(path), binary=Path(sudo), timeout=30, ok=False)
    assert revert.returncode == 0, f"sudo ug revert failed:\n{revert.stdout}\n{revert.stderr}"
    assert not survivors, f"`ug revert` left {survivors}"
