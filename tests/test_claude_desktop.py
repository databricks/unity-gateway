"""Filesystem contract tests for Claude Desktop profile configuration."""

from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from ucode.agents.desktop import claude as desktop
from ucode.agents.desktop import claude_config as desktop_config
from ucode.os_compatibility import subprocess_cross_os


def _uuid() -> str:
    return str(uuid.uuid4())


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _seed_metadata(directory: Path, *, name: str = "Default") -> str:
    profile_id = _uuid()
    _write_json(
        directory / desktop.META_FILENAME,
        {"appliedId": profile_id, "entries": [{"id": profile_id, "name": name}]},
    )
    _write_json(directory / f"{profile_id}.json", {"inferenceProvider": "firstParty"})
    return profile_id


def _configure(
    state_path: Path,
    *,
    workspace: str = "https://workspace.example",
    models: tuple[str, ...] = ("databricks/anthropic/claude-sonnet-4", "openai/gpt-oss"),
    profile_key: str | None = None,
    custom_headers: dict[str, str] | None = None,
) -> desktop.ConfigureResult:
    return desktop.configure_claude_desktop(
        model_ids=models,
        base_url=f"{workspace}/ai-gateway/anthropic",
        helper_command="/Applications/Unity Gateway/bin/ug with spaces",
        helper_args=(
            "claude-desktop-auth",
            "--host",
            "host",
            "--profile",
            profile_key or "selectedprofile",
        ),
        custom_headers=custom_headers,
        state_path=state_path,
        profile_key=profile_key,
    )


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_render_profile_uses_exact_owned_fields_and_full_model_ids(tmp_path: Path) -> None:
    profile = desktop.render_profile(
        model_ids=("databricks/anthropic/claude-sonnet-4", "openai/gpt-oss-120b"),
        base_url="https://workspace.example/ai-gateway/anthropic",
        helper_command=tmp_path / "Program Files" / "Unity Gateway" / "ug",
        helper_args=("claude-desktop-auth", "--host", "host", "--profile", "selectedprofile"),
    )

    assert profile == {
        "inferenceProvider": "gateway",
        "inferenceGatewayBaseUrl": "https://workspace.example/ai-gateway/anthropic",
        "inferenceGatewayAuthScheme": "bearer",
        "inferenceCredentialKind": "helper-script",
        "inferenceCredentialHelper": str(tmp_path / "Program Files" / "Unity Gateway" / "ug"),
        "inferenceCredentialHelperArgs": [
            "claude-desktop-auth",
            "--host",
            "host",
            "--profile",
            "selectedprofile",
        ],
        "inferenceCredentialHelperTtlSec": 900,
        "inferenceCredentialHelperTimeoutSec": 300,
        "inferenceCredentialHelperSilentRefreshEnabled": True,
        "modelDiscoveryEnabled": False,
        "toolSearchEnabled": True,
        "inferenceModels": [
            {"name": "databricks/anthropic/claude-sonnet-4"},
            {"name": "openai/gpt-oss-120b"},
        ],
        "claudeAiImport": {"enabled": True},
    }
    assert "defaultModel" not in profile
    assert "inferenceGatewayCustomHeaders" not in profile


def test_render_profile_accepts_custom_headers(tmp_path: Path) -> None:
    profile = desktop.render_profile(
        model_ids=("system.ai.claude-opus-5-5",),
        base_url="https://workspace.example/ai-gateway/anthropic",
        helper_command=tmp_path / "ug",
        helper_args=("auth-helper",),
        custom_headers={"x-fake-header": "foo"},
    )

    assert profile["inferenceCustomHeaders"] == {"x-fake-header": "foo"}
    assert "alwaysStartWithDefaultModel" not in profile
    assert profile["inferenceModels"] == [{"name": "system.ai.claude-opus-5-5"}]


def test_render_profile_uses_refreshing_otel_helper_without_storing_credentials(tmp_path):
    profile = desktop.render_profile(
        model_ids=("system.ai.claude-sonnet-5",),
        base_url="https://workspace.example/ai-gateway/anthropic",
        helper_command=tmp_path / "ug",
        helper_args=("auth-helper",),
        otel_endpoint="https://workspace.example/ai-gateway/otel",
        otel_headers_helper=tmp_path / "otel-headers.sh",
    )

    assert {key: value for key, value in profile.items() if key.startswith("otlp")} == {
        "otlpEndpoint": "https://workspace.example/ai-gateway/otel",
        "otlpProtocol": "http/protobuf",
        "otlpHeadersHelper": str(tmp_path / "otel-headers.sh"),
        "otlpTracesEnabled": True,
    }
    assert "Authorization" not in json.dumps(profile)


def test_native_otel_helper_returns_current_headers_on_each_invocation(tmp_path):
    helper = tmp_path / (
        "headers with spaces.cmd" if sys.platform == "win32" else "headers with spaces.sh"
    )
    helper.write_bytes(
        desktop_config.render_otel_helper(
            [
                sys.executable,
                "-m",
                "ucode.cli",
                "otel-headers",
                "--host",
                "https://workspace.example",
                "--profile",
                "selected & profile",
            ],
            windows=sys.platform == "win32",
        ).encode("utf-8")
    )
    helper.chmod(0o700)
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
    }
    command = (
        [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", str(helper)]
        if sys.platform == "win32"
        else [str(helper)]
    )
    for token in ("first-component-token", "rotated-component-token"):
        result = subprocess_cross_os.run(
            command,
            env={**env, "DATABRICKS_BEARER": token},
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {"Authorization": f"Bearer {token}"}
    assert "component-token" not in helper.read_text()


def test_posix_otel_helper_preserves_literal_shell_arguments(tmp_path):
    arguments = ["spaces & $HOME; 'quoted'", "line\nbreak", "100% !value!"]
    command = [str(tmp_path / "python with spaces"), "otel-headers", *arguments]
    helper = desktop_config.render_otel_helper(command, windows=False)
    assert helper.startswith("#!/bin/sh\nexec ")
    assert shlex.split(helper.removeprefix("#!/bin/sh\nexec ")) == command


def test_native_otel_helper_preserves_arguments_and_child_failure(tmp_path):
    windows = sys.platform == "win32"
    helper = tmp_path / ("headers with spaces.cmd" if windows else "headers with spaces.sh")
    legacy_code_page = "@echo off\r\nchcp 437 >nul\r\n" if windows else ""
    arguments = [
        "spaces in profile",
        "profilé-工作区",
        "a&b|c<d>e^f(ghi)",
        "%UG_WRAPPER_TEST%",
        "bang!",
        "'quoted'",
        "C:\\dir\\",
        "profile\\\\",
        "after trailing backslashes",
    ]
    helper.write_bytes(
        (
            legacy_code_page
            + desktop_config.render_otel_helper(
                [
                    sys.executable,
                    "-c",
                    "import json,sys;print(json.dumps(sys.argv[1:]))",
                    *arguments,
                ],
                windows=windows,
            )
        ).encode("utf-8")
    )
    helper.chmod(0o700)
    command = (
        [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", str(helper)]
        if windows
        else [str(helper)]
    )
    result = subprocess_cross_os.run(
        command,
        env={**os.environ, "UG_WRAPPER_TEST": "must not expand"},
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == arguments

    helper.write_bytes(
        desktop_config.render_otel_helper(
            [sys.executable, "-c", "import sys;sys.stderr.write('Refresh failed');sys.exit(7)"],
            windows=windows,
        ).encode("utf-8")
    )
    result = subprocess_cross_os.run(
        command,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=10,
    )
    assert result.returncode == 7
    assert result.stdout == ""
    assert result.stderr == "Refresh failed"


def test_windows_otel_helper_quotes_all_args_and_disables_expansion():
    assert desktop_config.render_otel_helper(
        [r"C:\Program Files\Python!\python.exe", "--profile", "a&b|c<d>e^f(ghi)%NAME%!"],
        windows=True,
    ) == (
        "@echo off\r\nsetlocal DisableDelayedExpansion\r\nchcp 65001 >nul\r\n"
        '"C:\\Program Files\\Python!\\python.exe" "--profile" "a&b|c<d>e^f(ghi)%%NAME%%!"\r\n'
    )


def test_windows_otel_helper_escapes_trailing_backslashes():
    helper = desktop_config.render_otel_helper(
        ["python.exe", "--profile", "profile\\", "C:\\dir\\\\", "last"], windows=True
    )

    assert helper.splitlines()[-1] == (
        '"python.exe" "--profile" "profile\\\\" "C:\\dir\\\\\\\\" "last"'
    )


@pytest.mark.parametrize("argument", ['bad" & exit', "bad\rline", "bad\nline", "bad\0value"])
def test_windows_otel_helper_rejects_unsafe_batch_arguments(argument):
    with pytest.raises(desktop.ClaudeDesktopError, match="invalid characters"):
        desktop_config.render_otel_helper(["python.exe", argument], windows=True)


def test_render_profile_names_the_claude_model_behind_gateway_ids(tmp_path):
    model_ids = ["system.ai.claude-opus-5-5", "custom-model", "system.ai.claude-opus-5-5"]
    behaves_as = {model_ids[0]: "claude-opus-5-5", "not-listed": "claude-haiku-4-5"}

    profile = desktop.render_profile(
        model_ids=model_ids,
        model_id_to_display_name={model_ids[0]: "Claude Opus 5.5"},
        model_id_to_behaves_as=behaves_as,
        base_url="https://workspace.example/ai-gateway/anthropic",
        helper_command=tmp_path / "ug",
        helper_args=("auth-helper",),
    )

    opus = {
        "name": model_ids[0],
        "labelOverride": "Claude Opus 5.5",
        "behavesAs": "claude-opus-5-5",
    }
    assert profile["inferenceModels"] == [opus, {"name": "custom-model"}, opus]


def test_render_profile_uses_catalog_labels_without_changing_routing_ids(tmp_path):
    model_ids = ["system.ai.claude-sonnet-5", "custom/claude-opus-5", "claude-haiku-4-5"]
    model_ids.append(model_ids[0])
    display_names = {
        model_ids[0]: "Claude Sonnet 5 — Fast",
        model_ids[1]: "",
        "not-in-catalog": "Unused label",
    }
    original_names = dict(display_names)

    profile = desktop.render_profile(
        model_ids=model_ids,
        model_id_to_display_name=display_names,
        base_url="https://workspace.example/ai-gateway/anthropic",
        helper_command=tmp_path / "ug",
        helper_args=("auth-helper",),
    )

    assert profile["inferenceModels"] == [
        {"name": model_ids[0], "labelOverride": "Claude Sonnet 5 — Fast"},
        {"name": model_ids[1]},
        {"name": model_ids[2]},
        {"name": model_ids[0], "labelOverride": "Claude Sonnet 5 — Fast"},
    ]
    assert display_names == original_names
    display_names[model_ids[0]] = "Changed later"
    assert profile["inferenceModels"][0]["labelOverride"] == "Claude Sonnet 5 — Fast"


def test_render_profile_preserves_model_order_duplicates_and_literal_helper_args(tmp_path):
    model_ids = ["model-b", "model-a", "model-b"]
    helper_args = ["auth-helper", "--profile", "profile with spaces"]
    headers = {"x-team": "aig"}

    profile = desktop.render_profile(
        model_ids=model_ids,
        base_url="https://workspace.example/ai-gateway/anthropic",
        helper_command=tmp_path / "ug",
        helper_args=helper_args,
        custom_headers=headers,
    )
    model_ids.append("later-model")
    helper_args.append("later-arg")
    headers["x-team"] = "changed"

    assert profile["inferenceModels"] == [
        {"name": "model-b"},
        {"name": "model-a"},
        {"name": "model-b"},
    ]
    assert profile["inferenceCredentialHelperArgs"] == [
        "auth-helper",
        "--profile",
        "profile with spaces",
    ]
    assert profile["inferenceCustomHeaders"] == {"x-team": "aig"}


def test_configure_registers_reserved_profile_without_comment(tmp_path, directory):
    result = _configure(tmp_path / "state.json", profile_key="my profile")
    assert result.profile_id == desktop.PROFILE_ID
    assert result.profile_path == directory / f"{desktop.PROFILE_ID}.json"
    assert _read(result.metadata_path) == {
        "entries": [{"id": desktop.PROFILE_ID, "name": "Unity Gateway - my profile"}],
        "appliedId": desktop.PROFILE_ID,
    }
    assert "_comment" not in _read(result.profile_path)
    assert "coworkEgressAllowedHosts" not in _read(result.profile_path)
    assert result.changed


def test_reconfigure_removes_legacy_comment_and_preserves_unrelated_profiles(tmp_path, directory):
    prior = _seed_metadata(directory)
    state_path = tmp_path / "state.json"
    result = _configure(state_path)
    profile = _read(result.profile_path)
    profile["_comment"] = "Generated by Unity Gateway (ug). Do not edit manually."
    _write_json(result.profile_path, profile)
    unchanged_paths = [directory / f"{prior}.json", result.metadata_path, state_path]
    before = {path: path.read_bytes() for path in unchanged_paths}

    assert _configure(state_path).changed
    assert "_comment" not in _read(result.profile_path)
    assert {path: path.read_bytes() for path in unchanged_paths} == before
    assert not _configure(state_path).changed


@pytest.mark.parametrize("contents", [b"{broken", b"[]", b"null", b"\\xff", b'{"unknown": true}'])
def test_configure_rebuilds_owned_profile_fields_without_records(tmp_path, directory, contents):
    directory.mkdir()
    path = directory / f"{desktop.PROFILE_ID}.json"
    path.write_bytes(contents)
    _write_json(
        directory / desktop.META_FILENAME,
        {
            "entries": [{"id": desktop.PROFILE_ID, "name": "Old label", "stale": True}],
            "appliedId": desktop.PROFILE_ID,
            "unrelated": {"keep": True},
        },
    )
    state_path = tmp_path / "state.json"
    result = _configure(state_path)
    assert result.profile_path == path
    assert _read(path)["inferenceProvider"] == "gateway"
    assert "unknown" not in _read(path)
    assert _read(result.metadata_path) == {
        "entries": [{"id": desktop.PROFILE_ID, "name": "Unity Gateway"}],
        "appliedId": desktop.PROFILE_ID,
        "unrelated": {"keep": True},
    }
    assert desktop.revert_claude_desktop(state_path=state_path).changed
    assert not path.exists()
    assert not state_path.exists()
    assert _read(result.metadata_path) == {"entries": [], "unrelated": {"keep": True}}


@pytest.mark.parametrize("change", ["models", "workspace", "workspace-selector"])
def test_reconfigure_preserves_connectors_only_for_same_workspace(tmp_path, directory, change):
    state_path = tmp_path / "state.json"
    result = _configure(state_path)
    profile = _read(result.profile_path)
    connectors = [{"name": "slack", "transport": "stdio", "command": "/old-ug", "args": []}]
    profile["managedMcpServers"] = connectors
    if change == "workspace-selector":
        profile["inferenceCustomHeaders"] = {"X-Databricks-Workspace-Id": "previous"}
    _write_json(result.profile_path, profile)

    _configure(
        state_path,
        workspace="https://other.example" if change == "workspace" else "https://workspace.example",
        models=("new-claude-model",),
    )

    updated = _read(result.profile_path)
    assert updated["inferenceModels"] == [{"name": "new-claude-model"}]
    assert updated.get("managedMcpServers", []) == (connectors if change == "models" else [])


@pytest.mark.parametrize(
    "allowed_hosts",
    [
        pytest.param(["docs.example.com", "*.example.corp"], id="allow-selected-hosts"),
        pytest.param([], id="deny-all-hosts"),
    ],
)
def test_reconfigure_preserves_cowork_egress_hosts_for_same_workspace(
    tmp_path, directory, allowed_hosts
):
    state_path = tmp_path / "state.json"
    first = _configure(state_path)
    profile = _read(first.profile_path)
    profile["coworkEgressAllowedHosts"] = allowed_hosts
    _write_json(first.profile_path, profile)

    refreshed = _configure(state_path, models=("updated-model",))

    assert refreshed.profile_path == first.profile_path
    assert _read(refreshed.profile_path)["coworkEgressAllowedHosts"] == allowed_hosts


@pytest.mark.parametrize(
    "workspace_change",
    ["workspace-url", "workspace-selector"],
)
def test_workspace_switch_drops_network_preferences_and_refreshes_owned_fields(
    tmp_path, directory, workspace_change
):
    state_path = tmp_path / "state.json"
    original_selector = {"X-Databricks-Workspace-Id": "workspace-a"}
    first = _configure(state_path, profile_key="first", custom_headers=original_selector)
    profile = _read(first.profile_path)
    preferences = {
        "coworkEgressAllowedHosts": ["docs.example.com"],
        "allowedWorkspaceFolders": [
            {"path": "~/Projects", "mode": "ro", "isDefaultSelected": True}
        ],
        "disabledBuiltinTools": ["WebSearch"],
        "builtinBrowserAllowedDomains": ["docs.example.com"],
        "egressProxyUrl": "https://proxy.example.com",
    }
    profile.update(
        preferences,
        futureCapabilityPreference={"enabled": False},
        inferenceGatewayApiKey="stale-secret",
        gatewayUrl="https://old-workspace.example/gateway",
        workspaceUrl="https://old-workspace.example",
        gatewayHost="https://old-workspace.example",
        xDatabricksHeaders={"X-Workspace": "old"},
        defaultModel="old-model",
        alwaysStartWithDefaultModel=True,
        autoModeClassifierModel="old-model",
        organizationInstructions="stale policy",
        orgPluginSettings={"stale": True},
        otlpEndpoint="https://old-workspace.example/otel",
        managedMcpServers=[{"name": "old-server", "command": "/old/ug", "args": []}],
        mcpServers={"old-server": {"command": "/old/ug"}},
    )
    _write_json(first.profile_path, profile)

    if workspace_change == "workspace-url":
        workspace = "https://new-workspace.example"
        selector = original_selector
    else:
        workspace = "https://workspace.example"
        selector = {"X-Databricks-Workspace-Id": "workspace-b"}
    refreshed = _configure(
        state_path,
        workspace=workspace,
        models=("new-model",),
        profile_key="second",
        custom_headers=selector,
    )

    updated = _read(refreshed.profile_path)
    assert updated["allowedWorkspaceFolders"] == preferences["allowedWorkspaceFolders"]
    assert updated["disabledBuiltinTools"] == preferences["disabledBuiltinTools"]
    assert "coworkEgressAllowedHosts" not in updated
    assert "builtinBrowserAllowedDomains" not in updated
    assert "egressProxyUrl" not in updated
    assert "futureCapabilityPreference" not in updated
    assert updated["inferenceGatewayBaseUrl"].startswith(f"{workspace}/")
    assert (
        updated["inferenceCustomHeaders"]["X-Databricks-Workspace-Id"]
        == selector["X-Databricks-Workspace-Id"]
    )
    assert updated["inferenceModels"] == [{"name": "new-model"}]
    assert updated["inferenceCredentialHelperArgs"][-1] == "second"
    assert "inferenceGatewayApiKey" not in updated
    assert "gatewayUrl" not in updated
    assert "workspaceUrl" not in updated
    assert "gatewayHost" not in updated
    assert "xDatabricksHeaders" not in updated
    assert "defaultModel" not in updated
    assert "alwaysStartWithDefaultModel" not in updated
    assert "autoModeClassifierModel" not in updated
    assert "organizationInstructions" not in updated
    assert "orgPluginSettings" not in updated
    assert "otlpEndpoint" not in updated
    assert "managedMcpServers" not in updated
    assert "mcpServers" not in updated


@pytest.mark.parametrize("allowed_hosts", ["docs.example.com", ["docs.example.com", None]])
def test_configure_skips_malformed_cowork_egress_hosts(tmp_path, directory, allowed_hosts, capsys):
    result = _configure(tmp_path / "state.json")
    profile = _read(result.profile_path)
    profile["coworkEgressAllowedHosts"] = allowed_hosts
    _write_json(result.profile_path, profile)
    refreshed = _configure(
        tmp_path / "state.json",
        workspace="https://next-workspace.example",
        models=("updated-model",),
    )

    updated = _read(refreshed.profile_path)
    assert updated["inferenceGatewayBaseUrl"].startswith("https://next-workspace.example/")
    assert "coworkEgressAllowedHosts" not in updated
    assert "Ignoring invalid Claude Desktop coworkEgressAllowedHosts" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("allowedWorkspaceFolders", [{"path": 42, "mode": "ro"}]),
        ("disabledBuiltinTools", [42]),
        ("builtinBrowserAllowedDomains", "docs.example.com"),
        ("egressProxyUrl", ["https://proxy.example.com"]),
    ],
)
def test_configure_skips_malformed_profile_preferences(tmp_path, directory, key, value, capsys):
    state_path = tmp_path / "state.json"
    result = _configure(state_path)
    profile = _read(result.profile_path)
    profile[key] = value
    _write_json(result.profile_path, profile)

    refreshed = _configure(state_path, models=("updated-model",))

    updated = _read(refreshed.profile_path)
    assert updated["inferenceModels"] == [{"name": "updated-model"}]
    assert key not in updated
    assert f"Ignoring invalid Claude Desktop {key}" in capsys.readouterr().out


def test_repeat_configure_and_workspace_switch_replace_same_file(tmp_path, directory):
    prior = _seed_metadata(directory)
    state_path = tmp_path / "state.json"
    first = _configure(state_path, profile_key="first")
    state_before = state_path.read_bytes()
    assert not _configure(state_path, profile_key="first").changed
    second = _configure(state_path, workspace="https://other.example", profile_key="second")
    assert second.profile_path == first.profile_path
    assert _read(second.profile_path)["inferenceGatewayBaseUrl"].startswith(
        "https://other.example/"
    )
    assert _read(second.profile_path)["inferenceCredentialHelperArgs"][-1] == "second"
    assert _read(second.metadata_path)["entries"][-1]["name"] == "Unity Gateway - second"
    assert state_path.read_bytes() == state_before
    assert len(list(directory.glob("*.json"))) == 3
    desktop.revert_claude_desktop(state_path=state_path)
    assert not second.profile_path.exists()
    assert _read(second.metadata_path)["appliedId"] == prior


def test_configure_leaves_unrelated_and_old_generated_profiles_untouched(tmp_path, directory):
    prior = _seed_metadata(directory, name="Unity Gateway")
    old_id = _uuid()
    old_path = directory / f"{old_id}.json"
    _write_json(old_path, {"legacy": True})
    metadata = _read(directory / desktop.META_FILENAME)
    metadata["entries"].append({"id": old_id, "name": "Unity Gateway", "extra": "keep"})
    metadata["extra"] = {"keep": True}
    _write_json(directory / desktop.META_FILENAME, metadata)
    files_before = {path.name: path.read_bytes() for path in directory.iterdir()}
    state_path = tmp_path / "state.json"
    result = _configure(state_path)
    assert _read(result.metadata_path)["entries"][:-1] == metadata["entries"]
    assert _read(result.metadata_path)["extra"] == {"keep": True}
    desktop.revert_claude_desktop(state_path=state_path)
    assert _read(result.metadata_path) == metadata
    assert _read(result.metadata_path)["appliedId"] == prior
    for name, contents in files_before.items():
        if name != desktop.META_FILENAME:
            assert (directory / name).read_bytes() == contents


def test_repeat_configure_preserves_equivalent_json_bytes(tmp_path, directory):
    state_path = tmp_path / "state.json"
    result = _configure(state_path)
    paths = [result.profile_path, result.metadata_path, state_path]
    for path in paths:
        path.write_bytes((json.dumps(_read(path), sort_keys=True) + "\n").encode("utf-8"))
    before = {path: path.read_bytes() for path in paths}

    assert not _configure(state_path).changed
    assert {path: path.read_bytes() for path in paths} == before


@pytest.mark.parametrize("profile_key", ["team profile", "研发", None])
def test_configure_replaces_renamed_entry_and_revert_removes_it(tmp_path, directory, profile_key):
    state_path = tmp_path / "state.json"
    result = _configure(state_path)
    metadata = _read(result.metadata_path)
    metadata["entries"][0]["name"] = "Renamed by hand"
    _write_json(result.metadata_path, metadata)
    _configure(state_path, profile_key=profile_key)
    assert _read(result.metadata_path)["entries"] == [
        {
            "id": desktop.PROFILE_ID,
            "name": f"Unity Gateway - {profile_key}" if profile_key else "Unity Gateway",
        }
    ]
    metadata["entries"][0]["name"] = "Renamed again"
    _write_json(result.metadata_path, metadata)
    desktop.revert_claude_desktop(state_path=state_path)
    assert not result.profile_path.exists()
    assert _read(result.metadata_path) == {"entries": []}


def test_configure_refreshes_owned_fields_and_drops_unallowlisted_fields(tmp_path, directory):
    state_path = tmp_path / "state.json"
    result = _configure(state_path)
    profile = _read(result.profile_path)
    for key in profile:
        profile[key] = "edited"
    profile["inferenceCustomHeaders"] = {"old": "value"}
    profile["unknown"] = {"remove": True}
    _write_json(result.profile_path, profile)
    assert _configure(state_path).changed
    refreshed = _read(result.profile_path)
    assert refreshed["inferenceProvider"] == "gateway"
    assert "unknown" not in refreshed
    assert "inferenceCustomHeaders" not in refreshed


@pytest.mark.parametrize("deleted", ["profile", "entry", "both", "metadata"])
def test_configure_recreates_deleted_profile_and_registration(tmp_path, directory, deleted):
    prior = _seed_metadata(directory)
    state_path = tmp_path / "state.json"
    result = _configure(state_path)
    if deleted in ("profile", "both"):
        result.profile_path.unlink()
    if deleted == "metadata":
        result.metadata_path.unlink()
    elif deleted in ("entry", "both"):
        metadata = _read(result.metadata_path)
        metadata["entries"] = [entry for entry in metadata["entries"] if entry["id"] == prior]
        _write_json(result.metadata_path, metadata)
    _configure(state_path)
    assert result.profile_path.is_file()
    metadata = _read(result.metadata_path)
    assert metadata["appliedId"] == desktop.PROFILE_ID
    assert sum(entry["id"] == desktop.PROFILE_ID for entry in metadata["entries"]) == 1
    desktop.revert_claude_desktop(state_path=state_path)
    assert not result.profile_path.exists()
    assert all(
        entry["id"] != desktop.PROFILE_ID for entry in _read(result.metadata_path)["entries"]
    )


@pytest.mark.parametrize("contents", [b"{broken", b"[]", b'{"manually": "changed"}'])
@pytest.mark.parametrize("state_exists", [True, False])
def test_revert_deletes_reserved_profile_even_if_edited_or_unrecorded(
    tmp_path, directory, contents, state_exists
):
    state_path = tmp_path / "state.json"
    prior = _seed_metadata(directory)
    result = _configure(state_path)
    result.profile_path.write_bytes(contents)
    if not state_exists:
        state_path.unlink()
    assert desktop.revert_claude_desktop(state_path=state_path).changed
    assert not result.profile_path.exists()
    metadata = _read(result.metadata_path)
    assert metadata["entries"] == [{"id": prior, "name": "Default"}]
    assert metadata.get("appliedId") == (prior if state_exists else None)
    assert not desktop.revert_claude_desktop(state_path=state_path).changed


@pytest.mark.parametrize("selection", ["other", "missing-file", "missing-entry", "none"])
def test_revert_preserves_selection_or_avoids_dangling_selection(tmp_path, directory, selection):
    prior = _seed_metadata(directory)
    state_path = tmp_path / "state.json"
    result = _configure(state_path)
    metadata = _read(result.metadata_path)
    if selection == "other":
        metadata["appliedId"] = prior
    elif selection == "missing-file":
        (directory / f"{prior}.json").unlink()
    elif selection == "missing-entry":
        metadata["entries"] = [entry for entry in metadata["entries"] if entry["id"] != prior]
    else:
        metadata.pop("appliedId")
    _write_json(result.metadata_path, metadata)
    desktop.revert_claude_desktop(state_path=state_path)
    assert _read(result.metadata_path).get("appliedId") == (prior if selection == "other" else None)


def test_reconfigure_saves_most_recent_non_ug_selection(tmp_path, directory):
    _seed_metadata(directory)
    state_path = tmp_path / "state.json"
    result = _configure(state_path)
    selected = _uuid()
    _write_json(directory / f"{selected}.json", {"other": True})
    metadata = _read(result.metadata_path)
    metadata["entries"].append({"id": selected, "name": "Other"})
    metadata["appliedId"] = selected
    _write_json(result.metadata_path, metadata)
    _configure(state_path)
    _configure(state_path, workspace="https://other.example")
    desktop.revert_claude_desktop(state_path=state_path)
    assert _read(result.metadata_path)["appliedId"] == selected


@pytest.mark.parametrize("operation", ["configure", "revert"])
@pytest.mark.parametrize(
    "contents",
    [
        b"{bad",
        b"[]",
        b"{}",
        b'{"entries": [null]}',
        b'{"entries": [{"id": "../bad", "name": "bad"}]}',
        b'{"entries": [], "appliedId": null}',
    ],
)
def test_malformed_shared_metadata_fails_without_writes(tmp_path, directory, operation, contents):
    state_path = tmp_path / "state.json"
    result = _configure(state_path)
    result.metadata_path.write_bytes(contents)
    before = {p.name: p.read_bytes() for p in directory.iterdir()}
    state_before = state_path.read_bytes()
    with pytest.raises(desktop.ClaudeDesktopConflictError):
        if operation == "configure":
            _configure(state_path)
        else:
            desktop.revert_claude_desktop(state_path=state_path)
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == before
    assert state_path.read_bytes() == state_before


def test_revert_deletes_profile_without_shared_metadata(tmp_path, directory):
    state_path = tmp_path / "state.json"
    result = _configure(state_path)
    result.metadata_path.unlink()
    assert desktop.revert_claude_desktop(state_path=state_path).changed
    assert not result.profile_path.exists()
    assert not result.metadata_path.exists()
    assert not state_path.exists()


@pytest.mark.parametrize("operation", ["configure", "revert"])
@pytest.mark.parametrize("failed_file", ["profile", "metadata", "state"])
@pytest.mark.parametrize("existing", ["absent", "unrecorded", "configured"])
def test_write_failure_rolls_back_exact_bytes(
    tmp_path, directory, monkeypatch, operation, failed_file, existing
):
    _seed_metadata(directory)
    state_path = tmp_path / "state.json"
    profile_path = directory / f"{desktop.PROFILE_ID}.json"
    if existing == "unrecorded":
        profile_path.write_bytes(b"{malformed original\\xff")
    elif existing == "configured":
        _configure(state_path)
    if operation == "revert":
        _configure(state_path)
        profile_path.write_bytes(b"{malformed original\\xff")
    if operation == "configure" and existing == "configured":
        metadata = _read(directory / desktop.META_FILENAME)
        metadata.pop("appliedId")
        _write_json(directory / desktop.META_FILENAME, metadata)
    before = {p.name: p.read_bytes() for p in directory.iterdir()}
    state_before = state_path.read_bytes() if state_path.exists() else None
    targets = {
        "profile": profile_path,
        "metadata": directory / desktop.META_FILENAME,
        "state": state_path,
    }
    write = desktop_config._write_or_remove
    failed = False

    def fail_once(path, contents, *, mode):
        nonlocal failed
        if path == targets[failed_file] and not failed:
            failed = True
            raise OSError("simulated write failure")
        write(path, contents, mode=mode)

    monkeypatch.setattr(desktop_config, "_write_or_remove", fail_once)
    with pytest.raises(desktop.ClaudeDesktopError, match="rolled back"):
        if operation == "configure":
            _configure(state_path, models=("new-model",), profile_key="updated")
        else:
            desktop.revert_claude_desktop(state_path=state_path)
    assert failed
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == before
    assert (state_path.read_bytes() if state_path.exists() else None) == state_before


@pytest.mark.parametrize("operation", ["configure", "revert"])
@pytest.mark.parametrize("contents", [b"{broken", b"[]", b'{"prior_applied": "../escape"}'])
def test_invalid_selection_state_preserves_existing_files(tmp_path, directory, operation, contents):
    state_path = tmp_path / "state.json"
    _configure(state_path)
    state_path.write_bytes(contents)
    before = {p.name: p.read_bytes() for p in directory.iterdir()}
    with pytest.raises(desktop.ClaudeDesktopConflictError):
        if operation == "configure":
            _configure(state_path, models=("updated-model",))
        else:
            desktop.revert_claude_desktop(state_path=state_path)
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == before
    assert state_path.read_bytes() == contents


@pytest.mark.parametrize("malformed", ["duplicate", "name", "id", "applied"])
def test_metadata_validation_rejects_unsafe_entries_without_writes(tmp_path, directory, malformed):
    state_path = tmp_path / "state.json"
    prior = _seed_metadata(directory)
    metadata = _read(directory / desktop.META_FILENAME)
    if malformed == "duplicate":
        metadata["entries"].append({"id": prior, "name": "Duplicate"})
    elif malformed == "name":
        metadata["entries"][0]["name"] = None
    elif malformed == "id":
        metadata["entries"][0]["id"] = 1
    else:
        metadata["appliedId"] = "../escape"
    _write_json(directory / desktop.META_FILENAME, metadata)
    before = {p.name: p.read_bytes() for p in directory.iterdir()}
    with pytest.raises(desktop.ClaudeDesktopConflictError):
        _configure(state_path)
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == before
    assert not state_path.exists()


def test_writer_rejects_concurrent_changes_without_overwrite(tmp_path):
    path = tmp_path / "profile.json"
    path.write_bytes(b"changed")
    with pytest.raises(desktop.ClaudeDesktopConflictError, match="changed during setup"):
        desktop_config.write_configuration([(path, b"original", b'{"new": true}', 0o600)])
    assert path.read_bytes() == b"changed"


@pytest.mark.parametrize("contents", [b'{"enabled": true}', b"#!/bin/sh\nexit 0\n", b"\xff\x00"])
@pytest.mark.parametrize("mode", [0o600, 0o700])
def test_writer_uses_explicit_permissions_independently_of_contents(tmp_path, contents, mode):
    path = tmp_path / "nested" / "helper.cmd"
    assert desktop_config.write_configuration([(path, None, contents, mode)])
    assert path.read_bytes() == contents
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == mode
    assert path.stat().st_mode & stat.S_IWUSR
    assert not desktop_config.write_configuration([(path, contents, contents, mode)])

    assert desktop_config.write_configuration([(path, contents, None, mode)])
    assert not path.exists()


def test_writer_failed_atomic_replace_restores_bytes_and_permissions(tmp_path, monkeypatch):
    directory = tmp_path / "files"
    directory.mkdir()
    path = directory / "existing.cmd"
    original = b"original\xff\x00"
    path.write_bytes(original)
    path.chmod(0o640)
    original_mode = stat.S_IMODE(path.stat().st_mode)
    new_path = directory / "new.json"
    replace = os.replace

    def fail_new_file(source, destination):
        if destination == new_path:
            raise OSError("simulated atomic replacement failure")
        replace(source, destination)

    monkeypatch.setattr(desktop_config.os, "replace", fail_new_file)
    with pytest.raises(desktop.ClaudeDesktopError, match="rolled back"):
        desktop_config.write_configuration(
            [(path, original, b"replacement", 0o700), (new_path, None, b"{}", 0o600)]
        )

    assert path.read_bytes() == original
    assert stat.S_IMODE(path.stat().st_mode) == original_mode
    assert list(directory.iterdir()) == [path]


@pytest.mark.parametrize("operation", ["configure", "revert"])
def test_profile_lock_timeout_preserves_files_and_closes_handle(
    tmp_path, directory, monkeypatch, operation
):
    state_path = tmp_path / "state.json"
    if operation == "revert":
        _configure(state_path)
    before = {path.name: path.read_bytes() for path in directory.glob("*.json")}
    state_before = state_path.read_bytes() if state_path.exists() else None
    handles = []

    def contended_lock(handle, *, timeout=None):
        assert timeout == 5
        handles.append(handle)
        raise TimeoutError("lock is held")

    monkeypatch.setattr(desktop_config, "acquire_exclusive_file_lock", contended_lock)
    monkeypatch.setattr(
        desktop_config, "release_file_lock", lambda *_args: pytest.fail("unacquired lock released")
    )

    with pytest.raises(desktop.ClaudeDesktopError, match="Timed out"):
        if operation == "configure":
            _configure(state_path)
        else:
            desktop.revert_claude_desktop(state_path=state_path)

    assert handles[0].closed
    assert {path.name: path.read_bytes() for path in directory.glob("*.json")} == before
    assert (state_path.read_bytes() if state_path.exists() else None) == state_before


def test_native_library_leaves_parent_metadata_untouched(tmp_path: Path, directory: Path) -> None:
    _seed_metadata(directory)
    parent_metadata = directory.parent / desktop.META_FILENAME
    _write_json(parent_metadata, {"owner": "user"})
    before = parent_metadata.read_bytes()
    state_path = tmp_path / "state.json"

    result = _configure(state_path)

    assert result.metadata_path == directory / desktop.META_FILENAME
    assert result.profile_path.parent == directory
    assert parent_metadata.read_bytes() == before


def test_existing_native_library_is_used_before_creating_metadata(
    tmp_path: Path, directory: Path
) -> None:
    directory.mkdir()

    result = _configure(tmp_path / "state.json")

    assert result.metadata_path == directory / desktop.META_FILENAME
    assert not (directory.parent / desktop.META_FILENAME).exists()


@pytest.fixture(params=["darwin", "win32", "linux"])
def native_directory(request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    local_app_data = tmp_path / "relocated local app data"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setattr(desktop, "sys", SimpleNamespace(platform=request.param))
    monkeypatch.setattr(desktop, "_claude_desktop_installed", lambda: False)
    roots = {
        "darwin": home / "Library" / "Application Support" / "Claude-3p",
        "win32": local_app_data / "Claude-3p",
        "linux": home / ".config" / "Claude-3p",
    }
    return roots[request.param] / "configLibrary"


@pytest.fixture
def directory(native_directory: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    native_directory.parent.mkdir(parents=True)
    monkeypatch.setattr(desktop, "_claude_desktop_installed", lambda: True)
    return native_directory


def test_native_configure_refresh_and_revert_use_platform_profile_store(
    native_directory: Path, tmp_path: Path
) -> None:
    default_id = _seed_metadata(native_directory)
    before = (native_directory / f"{default_id}.json").read_bytes()
    state_path = tmp_path / "state.json"

    configured = _configure(state_path)
    assert configured.profile_path.parent == native_directory
    assert configured.metadata_path == native_directory / desktop.META_FILENAME
    assert _read(configured.metadata_path)["appliedId"] == configured.profile_id

    refreshed = _configure(state_path, models=("system.ai.claude-sonnet-5",))
    assert refreshed.profile_id == configured.profile_id
    assert _read(refreshed.profile_path)["inferenceModels"] == [
        {"name": "system.ai.claude-sonnet-5"}
    ]
    reverted = desktop.revert_claude_desktop(state_path=state_path)
    assert reverted.changed is True
    assert _read(configured.metadata_path)["appliedId"] == default_id
    assert (native_directory / f"{default_id}.json").read_bytes() == before
    assert not configured.profile_path.exists()


def test_native_resolution_does_not_install_missing_app(
    native_directory: Path, tmp_path: Path
) -> None:
    with pytest.raises(desktop.ClaudeDesktopUnavailableError, match="will not install"):
        _configure(tmp_path / "state.json")
    assert not native_directory.parent.exists()
    assert not (tmp_path / "state.json").exists()


def test_native_revert_without_ownership_does_not_create_files(
    native_directory: Path, tmp_path: Path
) -> None:
    state_path = tmp_path / "state.json"

    result = desktop.revert_claude_desktop(state_path=state_path)

    assert result == desktop.RevertResult(profile_id=None, changed=False)
    assert not native_directory.parent.exists()
    assert not state_path.exists()


def test_native_resolution_initializes_library_after_app_has_opened(
    native_directory: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    native_directory.parent.mkdir(parents=True)
    monkeypatch.setattr(desktop, "_claude_desktop_installed", lambda: True)

    configured = _configure(tmp_path / "state.json")

    assert configured.profile_path.parent == native_directory
    assert _read(configured.metadata_path)["entries"] == [
        {"id": configured.profile_id, "name": desktop.PROFILE_NAME}
    ]


def test_native_library_file_is_rejected_without_modification(tmp_path, directory):
    directory.write_text("user-owned file", encoding="utf-8")
    state_path = tmp_path / "state.json"

    with pytest.raises(desktop.ClaudeDesktopUnavailableError, match="not a directory"):
        _configure(state_path)

    assert directory.read_text(encoding="utf-8") == "user-owned file"
    assert not state_path.exists()


def test_native_library_creation_failure_does_not_write_state(tmp_path, directory, monkeypatch):
    mkdir = Path.mkdir

    def deny_library_creation(path, *args, **kwargs):
        if path == directory:
            raise PermissionError("permission denied")
        return mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", deny_library_creation)
    state_path = tmp_path / "state.json"

    with pytest.raises(desktop.ClaudeDesktopUnavailableError, match="Could not initialize"):
        _configure(state_path)

    assert not directory.exists()
    assert not state_path.exists()


def test_windows_native_path_defaults_to_local_app_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert desktop.claude_desktop_directory(home=tmp_path, platform="win32") == (
        tmp_path / "AppData" / "Local" / "Claude-3p" / "configLibrary"
    )


def test_unrecognized_native_platform_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(desktop, "sys", SimpleNamespace(platform="freebsd"))
    with pytest.raises(desktop.ClaudeDesktopUnsupportedError, match="platform"):
        _configure(tmp_path / "state.json")
    assert not (tmp_path / "state.json").exists()
