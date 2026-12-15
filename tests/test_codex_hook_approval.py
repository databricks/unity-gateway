"""User review authorizes only the exact native-discovered UG handler."""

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
    monkeypatch.setattr(cli, "_stdin_is_interactive", lambda: True)
    return calls, overrides


@pytest.mark.parametrize("answer", ["y\n", "n\n", "\n"])
def test_prompt_defaults_no_and_approves_only_reviewed_native_identity(device, native, answer):
    calls, _ = native
    path = device.home / "config.toml"
    original = path.read_bytes()
    result = CliRunner().invoke(cli.app, ["codex-desktop-smart-routing", "on"], input=answer)
    assert result.exit_code == 0, result.output
    group = routing._hook_group(routing._installed_binding())
    assert group["matcher"] in result.output
    assert routing.hook_command(group) in result.output
    writes = [params for method, params in calls if method == "config/value/write"]
    if answer == "y\n":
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
    else:
        assert not writes
        assert "Approval remains manual" in result.output
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    "field,value",
    [
        ("source", "project"),
        ("sourcePath", "/other/hooks.json"),
        ("isManaged", True),
        ("enabled", False),
        ("command", "foreign"),
        ("eventName", "sessionStart"),
    ],
)
def test_foreign_or_disabled_metadata_cannot_be_approved(device, native, field, value):
    calls, overrides = native
    overrides[field] = value
    result = CliRunner().invoke(cli.app, ["codex-desktop-smart-routing", "on"], input="y\n")
    assert result.exit_code == 0, result.output
    assert not any(method == "config/value/write" for method, _ in calls)
    assert "Approval remains manual" in result.output


def test_hook_change_during_confirmation_never_writes_trust(device, native, monkeypatch):
    calls, overrides = native

    def confirm(*args, **kwargs):
        overrides["currentHash"] = "changed-during-review"
        return True

    monkeypatch.setattr(approval.typer, "confirm", confirm)
    result = CliRunner().invoke(cli.app, ["codex-desktop-smart-routing", "on"])
    assert result.exit_code == 0
    assert not any(method == "config/value/write" for method, _ in calls)


@pytest.mark.parametrize("flags,interactive", [([], False), (["--dry-run"], True)])
def test_noninteractive_or_dry_run_never_starts_approval(device, monkeypatch, flags, interactive):
    monkeypatch.setattr(cli, "_stdin_is_interactive", lambda: interactive)
    monkeypatch.setattr(approval, "_native_client", lambda: pytest.fail("approval started"))
    result = CliRunner().invoke(cli.app, [*flags, "codex-desktop-smart-routing", "on"])
    assert result.exit_code == 0, result.output


def test_unavailable_native_api_leaves_hook_installed_and_reports_manual_path(device, monkeypatch):
    monkeypatch.setattr(cli, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(
        approval, "_native_client", lambda: (_ for _ in ()).throw(OSError("unavailable"))
    )
    result = CliRunner().invoke(cli.app, ["codex-desktop-smart-routing", "on"])
    assert result.exit_code == 0
    assert routing._installed_binding() is not None
    assert "Approval remains manual" in result.output


def test_native_does_not_confirm_approval_is_reported_honestly(device, native):
    calls, overrides = native
    overrides["trustStatus"] = "untrusted"
    result = CliRunner().invoke(cli.app, ["codex-desktop-smart-routing", "on"], input="y\n")
    assert result.exit_code == 0
    assert any(method == "config/value/write" for method, _ in calls)
    assert "approved by native Codex" not in result.output
    assert "Approval remains manual" in result.output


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
    result = CliRunner().invoke(cli.app, ["codex-desktop-smart-routing", "on"], input="n\n")
    assert result.exit_code == 0, result.output
    assert routing.installed_group() is not None
    assert "Approval remains manual" in result.output


@pytest.mark.parametrize(
    "platform,expected", [("posix", "posix-handler"), ("nt", "windows-handler")]
)
def test_native_approval_uses_the_platform_handler(monkeypatch, platform, expected):
    monkeypatch.setattr(routing, "os", SimpleNamespace(name=platform))
    group = {"hooks": [{"command": "posix-handler", "command_windows": "windows-handler"}]}
    assert routing.hook_command(group) == expected
