"""CUJ: a published agent configuration hands GitHub Copilot a custom agent through its own
managed settings.

The admin's `agent_native_config.github_copilot.managed_settings` registers a `directory` plugin
marketplace and requires a plugin from it that ships a custom agent. `ug configure --global`
writes those keys into Copilot's machine-wide managed-settings.json, and a developer's
`ug copilot` session selects the plugin's agent and completes a turn through the gateway.
Copilot CLI loads plugins from a managed marketplace from 1.0.110 on, so this lane pins a newer
Copilot CLI than the other Copilot lanes.
"""

import json
import os
import shutil
from pathlib import Path

import pytest
from utils.constants import CLAUDE_TEST_MODEL, COPILOT_HEADLESS_FLAGS
from utils.evidence import (
    FileTask,
    assert_completed_task_model,
    copilot_ref,
    copilot_selected_models,
    fresh_id,
)
from utils.managed import MANAGED_CONFIG_FIXTURES, use_managed_config_fixture

pytestmark = [
    pytest.mark.live,
    pytest.mark.copilot,
    pytest.mark.managed_fixture,
    pytest.mark.copilot_native_config,
]

COPILOT_MANAGED_SETTINGS = Path("/etc/github-copilot/managed-settings.json")
MARKER = Path("/etc/unitygateway/agents-state.json")
FIXTURE = "copilot_native_config"


def _admin_settings() -> dict:
    raw = json.loads((MANAGED_CONFIG_FIXTURES / f"{FIXTURE}.json").read_text(encoding="utf-8"))
    (entry,) = raw["enabled_agents"]
    return entry["config"]["agent_native_config"]["github_copilot"]["managed_settings"]


def _json_lines(text: str) -> list[dict]:
    events = []
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


def _write_marketplace(root: Path, agent_name: str) -> None:
    (root / ".github" / "plugin").mkdir(parents=True)
    (root / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps(
            {
                "name": "ug-native",
                "owner": {"name": "Unity Gateway integration tests"},
                "plugins": [{"name": "ug-reviewers", "source": "./plugins/ug-reviewers"}],
            }
        ),
        encoding="utf-8",
    )
    plugin = root / "plugins" / "ug-reviewers"
    (plugin / "agents").mkdir(parents=True)
    (plugin / "plugin.json").write_text(
        json.dumps({"name": "ug-reviewers", "version": "1.0.0"}), encoding="utf-8"
    )
    (plugin / "agents" / f"{agent_name}.agent.md").write_text(
        "---\n"
        f"name: {agent_name}\n"
        "description: Answers questions about local files.\n"
        "---\n"
        "Answer the user's request about local files, using tools to read them.\n",
        encoding="utf-8",
    )


def test_ug_copilot_native_config_custom_agent_from_managed_marketplace(
    live_session, workspace, shared_ug, installed_binary
):
    """Scenario: an admin's published configuration sets GitHub Copilot managed settings that
    register a directory marketplace (created here) and require a plugin carrying a custom agent.
    An administrator runs `ug configure --global`; a developer then runs `ug configure` and
    `ug copilot --agent <plugin>:<agent>` on a file task.

    Expected: `ug configure --global` writes exactly the admin's keys into Copilot's
    machine-wide managed-settings.json and records it in the published-config marker; bare
    `copilot plugin list` lists the required plugin as enabled from the managed marketplace; the
    `ug copilot` session's events select the plugin's agent once, it starts on ug's Databricks
    provider, and its completed answer carries the file's unknown value; `ug revert`
    removes the managed settings and the marker. Claims no VS Code or GitHub Copilot app coverage.
    """
    session = live_session
    sudo = shutil.which("sudo")
    assert sudo, "The --global managed journey needs sudo."
    admin = _admin_settings()
    marketplace = Path(admin["extraKnownMarketplaces"]["ug-native"]["source"]["path"])
    for path in (COPILOT_MANAGED_SETTINGS, MARKER, marketplace):
        assert not path.exists(), f"{path} must not exist before the journey"
    agent_name = f"ug-native-{fresh_id()[:6]}"
    use_managed_config_fixture(session, FIXTURE)
    developer_path = session.env["PATH"]
    revert = None
    try:
        session.run(
            "-n",
            "install",
            "-d",
            "-m",
            "0755",
            "-o",
            str(os.getuid()),
            str(marketplace),
            binary=Path(sudo),
            timeout=30,
        )
        _write_marketplace(marketplace, agent_name)

        session.binary = shared_ug
        session.env["PATH"] = os.pathsep.join([str(shared_ug.parent), developer_path])
        session.run(
            "configure",
            "--global",
            "--agents",
            "copilot",
            "--workspace",
            workspace,
            "--skip-upgrade",
            timeout=300,
        )
        assert json.loads(COPILOT_MANAGED_SETTINGS.read_text(encoding="utf-8")) == admin
        assert COPILOT_MANAGED_SETTINGS.stat().st_uid == 0
        marker = json.loads(MARKER.read_text(encoding="utf-8"))
        assert marker["agents"]["copilot"]["paths"] == [str(COPILOT_MANAGED_SETTINGS)]

        session.binary = installed_binary
        session.env["PATH"] = developer_path
        session.run(
            "configure",
            "--agents",
            "copilot",
            "--workspace",
            workspace,
            "--skip-validate",
            "--skip-upgrade",
            "--disable-databricks-ai-tools",
        )
        assert json.loads(COPILOT_MANAGED_SETTINGS.read_text(encoding="utf-8")) == admin

        listed = session.run("plugin", "list", "--json", binary=session.which("copilot"))
        session.record("copilot-plugins.json", listed.stdout)
        plugins = [
            plugin
            for plugin in json.loads(listed.stdout)
            if plugin.get("name") == "ug-reviewers" and plugin.get("marketplace") == "ug-native"
        ]
        assert plugins and all(plugin.get("enabled") is True for plugin in plugins), listed.stdout

        task = FileTask(session)
        session.record("copilot-model.json", {"model": CLAUDE_TEST_MODEL, "agent": agent_name})
        result = session.run(
            "copilot",
            "--model",
            CLAUDE_TEST_MODEL,
            "--agent",
            f"ug-reviewers:{agent_name}",
            "-p",
            task.prompt,
            *COPILOT_HEADLESS_FLAGS,
            timeout=240,
        )
        task.assert_headless_answer("copilot", result)
        selected = [
            event["data"].get("agentName")
            for event in _json_lines(result.stdout)
            if event.get("type") == "subagent.selected"
        ]
        assert selected and set(selected) == {f"ug-reviewers:{agent_name}"}, selected
        assert_completed_task_model(session, "copilot", task.value, CLAUDE_TEST_MODEL)
        assert copilot_selected_models(session)[0] == copilot_ref("databricks", CLAUDE_TEST_MODEL)
    finally:
        revert = session.run(
            "-n", str(shared_ug), "revert", binary=Path(sudo), timeout=120, ok=False
        )
        if revert.returncode != 0:
            for leftover in (
                str(MARKER),
                "/etc/unitygateway/managed-settings.json",
                str(COPILOT_MANAGED_SETTINGS),
            ):
                session.run("-n", "rm", "-f", leftover, binary=Path(sudo), timeout=30, ok=False)
        session.run("-n", "rm", "-rf", str(marketplace), binary=Path(sudo), timeout=30, ok=False)
    assert revert.returncode == 0, f"sudo ug revert failed:\n{revert.stdout}\n{revert.stderr}"
    assert not COPILOT_MANAGED_SETTINGS.exists()
    assert not MARKER.exists()
