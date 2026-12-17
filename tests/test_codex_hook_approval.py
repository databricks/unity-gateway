"""Automatic approval authorizes only the exact native-discovered UG handler."""

import io
import json
import subprocess
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from ucode import cli
from ucode.agents.desktop import codex_hook_approval as approval
from ucode.agents.desktop import codex_routing as routing


@pytest.fixture
def native(device, monkeypatch):
    calls = []
    overrides = {}
    trusted = False

    def request(method, params):
        nonlocal trusted
        calls.append((method, params))
        if method == "config/value/write":
            trusted = True
            return {"status": "ok"}
        binding = routing._installed_binding()
        group = routing._hook_group(binding)
        hook = {
            "key": str(routing.hooks_path()) + ":pre_tool_use:0:0",
            "currentHash": "native-supplied-hash",
            "source": "user",
            "sourcePath": str(routing.hooks_path()),
            "eventName": "preToolUse",
            "handlerType": "command",
            "command": routing.hook_command(group),
            "matcher": group["matcher"],
            "enabled": True,
            "isManaged": False,
            "trustStatus": "trusted" if trusted else "untrusted",
            **overrides,
        }
        return {"data": [{"hooks": [hook], "errors": []}]}

    @contextmanager
    def client():
        yield request

    monkeypatch.setattr(approval, "_native_client", client)
    return calls, overrides


def test_noninteractive_on_approves_only_native_identity(device, native):
    calls, _ = native
    path = device.home / "config.toml"
    original = path.read_bytes()
    result = CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "on"])
    assert result.exit_code == 0, result.output
    writes = [params for method, params in calls if method == "config/value/write"]
    assert writes == [
        {
            "keyPath": "hooks.state",
            "value": {
                str(routing.hooks_path()) + ":pre_tool_use:0:0": {
                    "trusted_hash": "native-supplied-hash"
                }
            },
            "mergeStrategy": "upsert",
            "filePath": str(path),
        }
    ]
    assert calls[-1][0] == "hooks/list"
    assert "approved by native Codex" in result.output
    assert path.read_bytes() == original
    before_status = list(calls)
    assert CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "status"]).exit_code == 0
    assert calls == before_status
    assert CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "on"]).exit_code == 0
    assert len([method for method, _ in calls if method == "config/value/write"]) == 1
    assert CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "off"]).exit_code == 0
    assert path.read_bytes() == original


def test_approval_rejects_routing_command_from_another_install(device, native):
    calls, _ = native
    routing.configure(device.state)
    binding = routing._installed_binding()
    binding["python"] = str(device.root / "other-install" / "python")
    routing.hooks_path().write_text(
        json.dumps({"hooks": {"PreToolUse": [routing._hook_group(binding)]}})
    )
    assert not approval.approve_hook()
    assert calls == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("source", "project"),
        ("sourcePath", "/other/hooks.json"),
        ("isManaged", True),
        ("enabled", False),
        ("command", "foreign"),
        ("eventName", "sessionStart"),
        ("handlerType", "other"),
        ("matcher", "^other$"),
        ("key", ""),
        ("currentHash", ""),
    ],
)
def test_foreign_or_disabled_metadata_cannot_be_approved(device, native, field, value):
    calls, overrides = native
    overrides[field] = value
    result = CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "on"], input="y\n")
    assert result.exit_code == 0, result.output
    assert not any(method == "config/value/write" for method, _ in calls)
    assert "Automatic approval failed" in result.output


def test_hook_change_during_approval_never_writes_trust(device, native, monkeypatch):
    calls, overrides = native

    review = approval._reviewable_hook

    def changed(*args, **kwargs):
        hook = review(*args, **kwargs)
        overrides["currentHash"] = "changed-during-review"
        return hook

    monkeypatch.setattr(approval, "_reviewable_hook", changed)
    result = CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "on"])
    assert result.exit_code == 0
    assert not any(method == "config/value/write" for method, _ in calls)


def test_hook_changed_after_write_is_not_reported_trusted(device, native, monkeypatch):
    calls, _ = native
    review = approval._reviewable_hook
    count = 0

    def changed(*args, **kwargs):
        nonlocal count
        hook = review(*args, **kwargs)
        count += 1
        if count == 3:
            routing.hooks_path().write_text('{"hooks": {"PreToolUse": []}}')
        return hook

    monkeypatch.setattr(approval, "_reviewable_hook", changed)
    result = CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "on"])
    assert any(method == "config/value/write" for method, _ in calls)
    assert "Automatic approval failed" in result.output
    assert "installed and trusted" not in result.output


def test_dry_run_never_starts_approval(device, monkeypatch):
    monkeypatch.setattr(approval, "_native_client", lambda: pytest.fail("approval started"))
    result = CliRunner().invoke(cli.app, ["--dry-run", "chatgpt-desktop-smart-routing", "on"])
    assert result.exit_code == 0, result.output


def test_unavailable_native_api_leaves_hook_installed_and_reports_manual_path(device, monkeypatch):
    monkeypatch.setattr(cli, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(
        approval, "_native_client", lambda: (_ for _ in ()).throw(OSError("unavailable"))
    )
    result = CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "on"])
    assert result.exit_code == 0
    assert routing._installed_binding() is not None
    output = " ".join(result.output.split())
    assert "not active until the hook is trusted" in output
    assert "Desktop Settings > Hooks" in output


def test_native_does_not_confirm_approval_is_reported_honestly(device, native):
    calls, overrides = native
    overrides["trustStatus"] = "untrusted"
    result = CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "on"], input="y\n")
    assert result.exit_code == 0
    assert any(method == "config/value/write" for method, _ in calls)
    assert "approved by native Codex" not in result.output
    assert "Automatic approval failed" in result.output


@pytest.mark.parametrize("kill_timeout", [False, True])
def test_native_protocol_initializes_and_closes_without_running_hooks(
    device, monkeypatch, kill_timeout
):
    incoming = io.StringIO(
        "\n".join(
            json.dumps(row)
            for row in [
                {"id": "initialize", "result": {}},
                {"method": "notification", "params": {}},
                {"id": "hooks/list", "result": {"data": []}},
            ]
        )
        + "\n"
    )
    outgoing = io.StringIO()
    terminated = []
    killed = []

    def wait(**kwargs):
        if kill_timeout:
            raise subprocess.TimeoutExpired("codex", 5)
        return 0

    process = SimpleNamespace(
        stdin=outgoing,
        stdout=incoming,
        poll=lambda: None,
        terminate=lambda: terminated.append(True),
        wait=wait,
        kill=lambda: killed.append(True),
    )
    launches = []

    def popen(argv, **kwargs):
        launches.append((argv, kwargs))
        return process

    monkeypatch.setattr(approval.subprocess_cross_os, "popen", popen)
    with pytest.raises(subprocess.TimeoutExpired) if kill_timeout else nullcontext():
        with approval._native_client() as request:
            assert request("hooks/list", {"cwds": [str(device.home)]}) == {"data": []}
            sent = [json.loads(line) for line in outgoing.getvalue().splitlines()]
            assert [row["method"] for row in sent] == ["initialize", "initialized", "hooks/list"]
            assert sent[0]["params"]["capabilities"] == {"experimentalApi": True}
    assert launches[0][0][-2:] == ["app-server", "--stdio"]
    assert launches[0][1]["cwd"] == device.home
    assert launches[0][1]["text"] is True
    assert terminated and incoming.closed and outgoing.closed
    assert bool(killed) is kill_timeout


def test_native_cleanup_timeout_preserves_installed_hook_and_manual_guidance(
    device, native, monkeypatch
):
    client = approval._native_client

    @contextmanager
    def slow_cleanup():
        with client() as request:
            yield request
        raise subprocess.TimeoutExpired("codex", 5)

    monkeypatch.setattr(approval, "_native_client", slow_cleanup)
    result = CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "on"], input="n\n")
    assert result.exit_code == 0, result.output
    assert routing.installed_group() is not None
    assert "Automatic approval failed" in result.output


@pytest.mark.parametrize(
    "platform,expected", [("posix", "posix-handler"), ("nt", "windows-handler")]
)
def test_native_approval_uses_the_platform_handler(monkeypatch, platform, expected):
    monkeypatch.setattr(routing, "os", SimpleNamespace(name=platform))
    group = {"hooks": [{"command": "posix-handler", "command_windows": "windows-handler"}]}
    assert routing.hook_command(group) == expected


def test_manual_codex_configure_retries_failed_native_approval(device, native, monkeypatch):
    import copy

    from ucode.agents import codex

    calls, overrides = native
    overrides["source"] = "project"
    assert CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "on"]).exit_code == 0
    assert not any(method == "config/value/write" for method, _ in calls)
    overrides.clear()
    monkeypatch.setattr(codex, "_explicit_configure", False)
    codex.write_tool_config(copy.deepcopy(device.state))
    assert not any(method == "config/value/write" for method, _ in calls)
    monkeypatch.setattr(codex, "_explicit_configure", True)
    codex.write_tool_config(copy.deepcopy(device.state))
    assert len([method for method, _ in calls if method == "config/value/write"]) == 1
    assert calls[-1][0] == "hooks/list"


@pytest.mark.parametrize("scope", [None, "--user", "--global"])
def test_configure_command_retries_native_approval_in_user_scopes(
    device, native, monkeypatch, scope
):
    import copy

    from ucode.agents import codex

    calls, overrides = native
    overrides["source"] = "project"
    assert CliRunner().invoke(cli.app, ["chatgpt-desktop-smart-routing", "on"]).exit_code == 0
    overrides.clear()
    monkeypatch.setattr(codex, "_explicit_configure", False)
    monkeypatch.setattr(cli, "install_databricks_cli", lambda: None)
    monkeypatch.setattr(cli, "install_tool_binary", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "_configure_global_from_agent_config", lambda **kwargs: None)
    monkeypatch.setattr(cli, "_check_machine_wide_only_request", lambda **kwargs: None)
    monkeypatch.setattr(
        cli,
        "configure_workspace_command",
        lambda *args, **kwargs: codex.write_tool_config(copy.deepcopy(device.state)),
    )
    args = ["configure", "--agent", "codex", "--workspace", device.state["workspace"]]
    result = CliRunner().invoke(cli.app, args + ([scope] if scope else []))
    if scope == "--global":
        assert result.exit_code == 1
        assert "machine-wide Codex settings" in result.output
    else:
        assert result.exit_code == 0, result.output
    writes = [params for method, params in calls if method == "config/value/write"]
    assert len(writes) == (0 if scope == "--global" else 1)
