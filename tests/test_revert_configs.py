"""`ug revert` leaves each agent exactly the user's own settings, and none of ug's."""

from __future__ import annotations

import json
import os
import stat
from unittest.mock import patch

import pytest

from tests.test_metrics import observations
from ucode import agents, cli, metrics
from ucode.agents import claude, codex, copilot, gemini, kilo, opencode, pi
from ucode.config_io import parse_dotenv, write_dotenv
from ucode.databricks import build_mcp_proxy_argv
from ucode.mcp import McpRevertResult
from ucode.state import is_tool_managed, load_state, mark_tool_managed, save_state

WS = "https://example.databricks.com"
OTHER_WS = "https://other.example.com"
TOKENS = ("dapi-fake-first", "dapi-fake-second")
STATE = {
    "claude_models": {"opus": "system.ai.claude-opus-5-6"},
    "codex_models": ["system.ai.gpt-6-luna"],
    "gemini_models": ["system.ai.gemini-4-neon"],
    "opencode_models": {"anthropic": ["system.ai.claude-opus-5-6"]},
}
JSON_AGENTS = {"kilo": kilo, "opencode": opencode, "pi": pi}
AGENTS = {**JSON_AGENTS, "gemini": gemini}
MODEL = {"gemini": "system.ai.gemini-4-neon"}
# Per agent: settings a user could have had before ug, and one they could add afterwards.
MINE = {"npm": "mine", "options": {"apiKey": "user-key"}}
BEFORE = {
    "kilo": {"theme": "dark", "provider": {"mine": MINE}, "model": "mine/a"},
    "opencode": {"theme": "dark", "provider": {"mine": MINE}, "model": "mine/a"},
    "pi": {"providers": {"mine": MINE}},
    "gemini": {"GEMINI_API_KEY": "user-key", "GEMINI_MODEL": "gemini-pro"},
}


@pytest.fixture(autouse=True)
def _no_agent_or_ug_binaries(monkeypatch):
    for module in AGENTS.values():
        monkeypatch.setattr(module, "agent_version", lambda _binary: "1.0.0")


def paths(tool):
    return agents.TOOL_SPECS[tool]["config_path"], agents.TOOL_SPECS[tool]["backup_path"]


def write(tool, times=1, workspace=WS, use_pat=False):
    """What `ug configure` and every launch do to the agent's config. Each time has a new token."""
    for token in (TOKENS * times)[:times]:
        state = {**load_state(), **STATE, "workspace": workspace, "use_pat": use_pat}
        AGENTS[tool].write_tool_config(
            state, MODEL.get(tool, "system.ai.claude-opus-5-6"), token=token
        )


def read(tool):
    path = paths(tool)[0]
    if not path.exists():
        return None
    return parse_dotenv(path) if tool == "gemini" else json.loads(path.read_text())


def save(tool, config, path=None):
    path = path or paths(tool)[0]
    path.parent.mkdir(parents=True, exist_ok=True)
    if tool == "gemini":
        write_dotenv(path, config)
    else:
        path.write_text(json.dumps(config))


def revert(code=0):
    """The real `ug revert`, without the parts that belong to other apps."""
    with (
        patch("ucode.agents.desktop.setup.revert_desktop", return_value="unchanged"),
        patch("ucode.cli.revert_mcp_configs", return_value=McpRevertResult({}, False)),
    ):
        assert cli.revert() == code


def files_with_a_token(tmp_path):
    return [
        str(path)
        for path in tmp_path.rglob("*")
        if path.is_file() and any(token in path.read_text(errors="ignore") for token in TOKENS)
    ]


@pytest.mark.parametrize("use_pat", [False, True])
@pytest.mark.parametrize("times", [1, 2, 4])
@pytest.mark.parametrize("tool", AGENTS)
def test_a_new_users_config_is_removed_with_its_token(tool, times, use_pat, tmp_path):
    write(tool, times, use_pat=use_pat)

    revert()

    assert read(tool) is None and not paths(tool)[1].exists()
    assert not pi.PI_SETTINGS_PATH.exists()
    assert files_with_a_token(tmp_path) == []


@pytest.mark.parametrize("times", [1, 3])
@pytest.mark.parametrize("tool", AGENTS)
def test_the_users_original_comes_back(tool, times, tmp_path):
    save(tool, BEFORE[tool])
    original = paths(tool)[0].read_text()
    write(tool, times)

    revert()

    assert paths(tool)[0].read_text() == original
    assert files_with_a_token(tmp_path) == []


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("tool", JSON_AGENTS)
def test_a_provider_added_after_setup_is_kept(tool, existing, tmp_path):
    if existing:
        save(tool, BEFORE[tool])
    write(tool, 2)
    key = "providers" if tool == "pi" else "provider"
    config = read(tool) or {}
    config[key]["added-later"] = MINE
    save(tool, config)
    write(tool)

    revert()

    kept = BEFORE[tool] if existing else {}
    assert read(tool) == {**kept, key: {**kept.get(key, {}), "added-later": MINE}}
    assert files_with_a_token(tmp_path) == []


@pytest.mark.parametrize("launch_first", [False, True])
@pytest.mark.parametrize("tool", AGENTS)
def test_a_backup_an_earlier_ug_made_of_its_own_config_is_not_restored(
    tool, launch_first, tmp_path
):
    write(tool)
    config, backup = paths(tool)
    backup.write_text(config.read_text())
    if launch_first:
        write(tool)

    revert()

    assert read(tool) is None and not backup.exists()
    assert files_with_a_token(tmp_path) == []


@pytest.mark.parametrize("tool", AGENTS)
def test_a_config_left_by_another_workspace_is_removed_too(tool, tmp_path):
    write(tool)
    save_state({"workspace": OTHER_WS})

    revert()

    assert read(tool) is None
    assert files_with_a_token(tmp_path) == []


@pytest.mark.parametrize("tool", ["kilo", "opencode"])
def test_an_original_with_comments_comes_back_unchanged(tool, tmp_path):
    config, _ = paths(tool)
    config.parent.mkdir(parents=True)
    original = '{\n  // my settings\n  "theme": "dark"\n}\n'
    config.write_text(original)
    write(tool, 2)

    revert()

    assert config.read_text() == original


@pytest.mark.parametrize("tool", JSON_AGENTS)
def test_a_config_ug_never_changed_keeps_its_formatting(tool):
    config, _ = paths(tool)
    config.parent.mkdir(parents=True)
    config.write_text('{"theme":   "dark"}')

    revert()

    assert config.read_text() == '{"theme":   "dark"}'


@pytest.mark.parametrize("tool", ["kilo", "opencode"])
def test_ugs_mcp_servers_do_not_count_as_the_users(tool):
    # `ug mcp add` can create the config before the agent is configured.
    AGENTS[tool].write_mcp_server_config("docs", build_mcp_proxy_argv(f"{WS}/mcp", WS))
    write(tool)

    assert not paths(tool)[1].exists()

    revert()

    assert read(tool) is None


@pytest.mark.parametrize("tool", ["kilo", "opencode"])
def test_a_users_own_mcp_proxy_server_is_theirs(tool):
    # `mcp-proxy` is also the name of a public tool.
    command = ["uvx", "mcp-proxy", "https://docs.example.com/sse"]
    mine = {
        "share": "disabled",
        "model": "anthropic/claude-x",
        "mcp": {"docs": {"type": "local", "command": command}},
    }
    save(tool, mine)
    write(tool, 2)

    assert json.loads(paths(tool)[1].read_text()) == mine

    revert()

    assert read(tool) == mine


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
@pytest.mark.parametrize("tool", ["kilo", "opencode", "gemini"])
def test_files_that_hold_a_token_are_private(tool):
    save(tool, BEFORE[tool])
    config, backup = paths(tool)
    config.chmod(0o644)

    write(tool)

    assert {stat.S_IMODE(path.stat().st_mode) for path in (config, backup)} == {0o600}


def test_a_config_managed_for_another_workspace_is_not_the_users():
    save_state(mark_tool_managed({"workspace": WS}, "claude", []))

    assert is_tool_managed({"workspace": OTHER_WS}, "claude")
    assert not is_tool_managed({"workspace": OTHER_WS}, "codex")


@pytest.mark.parametrize(
    ("backup", "ugs", "users"),
    [
        (
            lambda: claude.CLAUDE_BACKUP_PATH,
            '{"env": {"CLAUDE_CODE_USE_GATEWAY": "1"}}',
            '{"env": {"A": "1"}}',
        ),
        (lambda: codex.CODEX_BACKUP_PATH, 'model_provider = "Databricks"', 'model = "mine"'),
        (lambda: copilot.COPILOT_BACKUP_PATH, 'COPILOT_OFFLINE="true"', 'MINE="1"'),
    ],
    ids=["claude", "codex", "copilot"],
)
def test_a_backup_of_ugs_own_file_is_dropped(backup, ugs, users):
    path = backup()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(users)
    assert not agents.prepare_config_reverts()
    assert path.read_text() == users

    path.write_text(ugs)
    assert not agents.prepare_config_reverts()

    assert not path.exists()


def test_only_configuring_an_agent_counts_as_agent_configuration(metrics_recorder, monkeypatch):
    monkeypatch.setattr(pi, "write_tool_config", lambda state, *_args, **_kwargs: (state, "tok"))
    timed = metrics.AGENT_CONFIGURATION_DURATION_MS

    agents.prepare_config_reverts()
    assert observations(metrics_recorder, timed) == []

    agents.configure_tool("pi", {"workspace": WS, **STATE}, "system.ai.claude-opus-5-6")
    assert len(observations(metrics_recorder, timed)) == 1


@pytest.mark.parametrize("tool", AGENTS)
def test_an_agent_whose_cleanup_failed_is_left_for_the_next_revert(tool, monkeypatch, tmp_path):
    for name in AGENTS:
        write(name)
        config, backup = paths(name)
        backup.write_text(config.read_text())  # An earlier ug backed up its own config.
    before = [path.read_text() for path in paths(tool)]

    def fail():
        raise RuntimeError("read-only")

    with monkeypatch.context() as patched:
        patched.setattr(AGENTS[tool], "prepare_config_revert", fail)
        revert(code=1)

    assert [path.read_text() for path in paths(tool)] == before
    assert all(read(name) is None for name in AGENTS if name != tool)
    assert load_state().get("workspace") == WS

    revert()

    assert read(tool) is None and not paths(tool)[1].exists()
    assert files_with_a_token(tmp_path) == []


def test_no_agent_config_or_backup_path_in_tests_is_the_developers(tmp_path):
    for tool, spec in agents.TOOL_SPECS.items():
        for key in ("config_path", "backup_path"):
            assert spec[key].is_relative_to(tmp_path), (tool, key)
