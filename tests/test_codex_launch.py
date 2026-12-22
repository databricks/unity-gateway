import asyncio

import pytest

from ucode.agents.args import explicit_model_arg_value, has_explicit_model_arg
from ucode.smart_routing.codex_launch import CodexLaunch


def test_transport_preserves_native_model_permission_and_trust_choices():
    args = [
        "--no-daemon",
        "--add-dir",
        "extra dir",
        "-c",
        'model="chosen"',
        "resume",
        "saved",
        "-sread-only",
        "-anever",
        "--dangerously-bypass-hook-trust",
    ]
    launch = CodexLaunch.parse(args)
    assert launch.tui_args == [
        "-c",
        'model="chosen"',
        "resume",
        "saved",
        "--dangerously-bypass-hook-trust",
    ]
    assert set(launch.server_args[1::2]) == {
        'model="chosen"',
        'sandbox_mode="read-only"',
        'approval_policy="never"',
    }
    assert launch.additional_dirs == ["extra dir"]
    assert launch.permission_params == {"sandbox": "read-only", "approvalPolicy": "never"}
    assert "--dangerously-bypass-hook-trust" in launch.tui_args
    assert not CodexLaunch.parse(["--", "--add-dir", "literal"]).additional_dirs


@pytest.mark.parametrize("method", ["thread/start", "thread/resume", "thread/fork"])
def test_launch_requests_keep_configured_roots_and_read_only_policy(tmp_path, method):
    launch = CodexLaunch.parse(
        ["--add-dir=extra", "--sandbox", "read-only", "--ask-for-approval", "never"]
    )
    cwd = tmp_path / "work"
    configured = tmp_path / "configured"
    request = {
        "method": method,
        "params": {"cwd": str(cwd), "permissions": "workspace-write", "config": {"other": True}},
    }
    if method == "thread/start":
        request["params"].pop("permissions")
        request["params"].update(sandbox="read-only", approvalPolicy="never")

    async def config_read(name, params):
        assert name == "config/read" and params == {"cwd": str(cwd), "includeLayers": False}
        return {"config": {"sandbox_workspace_write": {"writable_roots": [str(configured)]}}}

    asyncio.run(launch.before_tui(request, config_read))
    assert request["params"] == {
        "cwd": str(cwd),
        "sandbox": "read-only",
        "approvalPolicy": "never",
        "config": {"other": True},
        "runtimeWorkspaceRoots": [str(cwd), str(configured), str(cwd / "extra")],
    }


def test_automatic_review_and_explicit_approval_precedence():
    launch = CodexLaunch.parse(["-anever", "--approve-for-me", "resume", "saved"])
    assert launch.permission_params == {
        "sandbox": "workspace-write",
        "approvalPolicy": "never",
        "approvalsReviewer": "auto_review",
    }


@pytest.mark.parametrize("args", [["-mchosen"], ["-m=chosen"], ["--model=chosen"]])
def test_attached_model_is_a_pin(args):
    assert has_explicit_model_arg(args)
    assert explicit_model_arg_value(args) == "chosen"


def test_named_profile_does_not_inherit_ignored_legacy_roots(tmp_path):
    launch = CodexLaunch.parse(["--add-dir", "extra"])
    message = {
        "method": "thread/resume",
        "params": {"cwd": str(tmp_path), "permissions": "read-only"},
    }

    async def config_read(*args):
        return {"config": {"sandbox_workspace_write": {"writable_roots": ["/not-selected"]}}}

    asyncio.run(launch.before_tui(message, config_read))
    assert message["params"]["runtimeWorkspaceRoots"] == [str(tmp_path), str(tmp_path / "extra")]


def test_later_native_navigation_keeps_its_own_permission_selection():
    launch = CodexLaunch.parse(["--sandbox", "read-only", "resume", "saved"])

    async def unused(*args):
        raise AssertionError("No configuration lookup is needed")

    asyncio.run(launch.before_tui({"method": "thread/resume", "params": {}}, unused))
    later = {"method": "thread/resume", "params": {"sandbox": "workspace-write"}}
    asyncio.run(launch.before_tui(later, unused))
    assert later["params"] == {"sandbox": "workspace-write"}


def test_new_chat_keeps_added_directory_only_in_the_launch_workspace(tmp_path):
    launch = CodexLaunch.parse(["--add-dir=extra", "--sandbox", "read-only", "resume", "saved"])

    async def config_read(*args):
        return {"config": {}}

    def send(method, **overrides):
        params = {"cwd": str(tmp_path), **overrides}
        asyncio.run(launch.before_tui({"method": method, "params": params}, config_read))
        return params

    assert send("thread/resume")["sandbox"] == "read-only"
    assert send("thread/start", sandbox="workspace-write") == {
        "cwd": str(tmp_path),
        "sandbox": "workspace-write",
        "runtimeWorkspaceRoots": [str(tmp_path), str(tmp_path / "extra")],
    }
    assert "runtimeWorkspaceRoots" not in send("thread/start", cwd=str(tmp_path / "other"))
    assert send("thread/start", runtimeWorkspaceRoots=[])["runtimeWorkspaceRoots"] == []
    for method in ("thread/resume", "thread/fork"):
        assert send(method) == {"cwd": str(tmp_path)}


def test_permission_table_assignments_preserve_native_replacement_order():
    launch = CodexLaunch.parse(
        [
            "resume",
            "saved",
            "-c",
            'sandbox_workspace_write={writable_roots=["/one"],network_access=false}',
            "-c",
            "sandbox_workspace_write.network_access=true",
            "-c",
            'sandbox_workspace_write={writable_roots=["/two"],network_access=false}',
        ]
    )
    assert launch.permission_config == {
        "sandbox_workspace_write": {"writable_roots": ["/two"], "network_access": False}
    }
