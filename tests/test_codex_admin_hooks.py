"""Component coverage for administrator-owned routing, without changing host policy."""

import io
import json
import os
import shlex
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import tomlkit

from ucode import config_io, managed_files
from ucode.smart_routing import codex_admin, orchestrator, v2
from ucode.smart_routing.session_env import SESSION_ENV_VAR


@pytest.fixture
def policy(tmp_path, monkeypatch):
    path = tmp_path / "requirements.toml"
    monkeypatch.setattr(codex_admin, "policy_path", lambda: path)
    monkeypatch.setattr(codex_admin, "_protected", lambda *a, **kw: None)
    monkeypatch.setattr(
        codex_admin, "_runtime", lambda: ("/opt/ug/bin/python", "/opt/ug/bin/databricks")
    )
    monkeypatch.setattr(codex_admin.system_cross_os, "is_admin", lambda: True)
    monkeypatch.setattr(managed_files, "_machine_wide_only", True)
    monkeypatch.setattr(managed_files, "managed_settings_skipped", lambda: False)
    monkeypatch.setattr(config_io, "_dry_run", False)
    return path


def test_provision_update_revert_preserve_foreign_policy(policy, monkeypatch):
    foreign = {"hooks": [{"type": "command", "command": "/opt/security/audit"}]}
    initial = {
        "allow_managed_hooks_only": True,
        "allowed_approval_policies": ["untrusted"],
        "hooks": {"PreToolUse": [foreign], "managed_dir": "/opt/security"},
    }
    policy.write_text(tomlkit.dumps(initial))
    codex_admin.provision()
    first = policy.read_text()
    codex_admin.provision()
    assert policy.read_text() == first
    assert codex_admin.available()
    monkeypatch.setattr(
        codex_admin, "_runtime", lambda: ("/opt/ug2/bin/python", "/opt/ug/bin/databricks")
    )
    codex_admin.provision()
    doc = tomlkit.parse(policy.read_text())
    assert doc["allow_managed_hooks_only"] is True
    assert doc["allowed_approval_policies"] == ["untrusted"]
    assert doc["hooks"]["managed_dir"] == "/opt/security"
    assert len(doc["hooks"]["PreToolUse"]) == 3
    assert "/opt/ug2/bin/python" in doc["hooks"]["PreToolUse"][1]["hooks"][0]["command"]
    assert "/opt/ug/bin/python " not in policy.read_text()
    codex_admin.revert()
    assert tomlkit.parse(policy.read_text()) == initial
    codex_admin.revert()
    assert not policy.with_name(codex_admin.MANIFEST_NAME).exists()


@pytest.mark.parametrize("scope", ["bare", "global", "user", "skip-os", "dry-run", "unprivileged"])
def test_only_explicit_admin_global_provisions(policy, monkeypatch, scope):
    monkeypatch.setattr(managed_files, "_machine_wide_only", scope not in ("bare", "user"))
    monkeypatch.setattr(
        managed_files, "managed_settings_skipped", lambda: scope in ("skip-os", "user")
    )
    monkeypatch.setattr(config_io, "_dry_run", scope == "dry-run")
    monkeypatch.setattr(codex_admin.system_cross_os, "is_admin", lambda: scope != "unprivileged")
    if scope == "unprivileged":
        with pytest.raises(RuntimeError, match="administrator"):
            codex_admin.provision()
    else:
        codex_admin.provision()
    assert policy.exists() is (scope == "global")


def test_interrupted_update_does_not_duplicate_handlers(policy, monkeypatch):
    codex_admin.provision()
    monkeypatch.setattr(
        codex_admin, "_runtime", lambda: ("/opt/new/bin/python", "/opt/ug/bin/databricks")
    )
    writer = codex_admin._write_public

    def fail_policy(path, content):
        if path == policy:
            raise OSError("disk full")
        writer(path, content)

    monkeypatch.setattr(codex_admin, "_write_public", fail_policy)
    with pytest.raises(OSError, match="disk full"):
        codex_admin.provision()
    monkeypatch.setattr(codex_admin, "_write_public", writer)
    codex_admin.provision()
    doc = tomlkit.parse(policy.read_text())
    assert all(
        len(doc["hooks"][event]) == len(groups)
        for event, groups in codex_admin.hook_groups("/opt/new/bin/python").items()
    )
    assert "/opt/ug/bin/python " not in policy.read_text()


def test_published_drop_without_retained_hooks_remains_a_deletion(policy, monkeypatch):
    monkeypatch.setattr(codex_admin, "_previous_published_policy", lambda: None)
    policy.write_text('model_provider = "Databricks"\n')
    with codex_admin.published_configure(enabled=False) as compose:
        assert compose(None) is None
        assert compose("") == ""


@pytest.mark.parametrize("feature_table", ["features", "feature_requirements"])
def test_published_rebuild_preserves_foreign_hooks(policy, monkeypatch, feature_table):
    monkeypatch.setattr(codex_admin, "_previous_published_policy", lambda: None)
    foreign = {"hooks": [{"type": "command", "command": "/opt/security/audit"}]}
    initial = {
        "allow_managed_hooks_only": True,
        feature_table: {"hooks": False},
        "hooks": {"PreToolUse": [foreign]},
    }
    policy.write_text(tomlkit.dumps(initial))
    with codex_admin.published_configure(enabled=True):
        policy.write_text('model_provider = "Databricks"\n')
    doc = tomlkit.parse(policy.read_text())
    assert doc["model_provider"] == "Databricks"
    assert doc["allow_managed_hooks_only"] is True
    assert doc[feature_table]["hooks"] is False
    assert doc["hooks"]["PreToolUse"][0] == foreign
    with codex_admin.published_configure(enabled=False):
        policy.unlink()
    assert tomlkit.parse(policy.read_text()) == initial


@pytest.mark.parametrize("feature_table", ["features", "feature_requirements"])
def test_published_rebuild_withdraws_removed_settings_and_keeps_external_hooks(
    policy, monkeypatch, feature_table
):
    external_hook = {"hooks": [{"type": "command", "command": "/opt/security/audit"}]}
    removed_published_hook = {"hooks": [{"type": "command", "command": "/opt/published/removed"}]}
    current_published_hook = {"hooks": [{"type": "command", "command": "/opt/published/current"}]}
    initial = {"hooks": {"PreToolUse": [external_hook], "managed_dir": "/opt/security"}}
    first_published = {
        "allow_managed_hooks_only": True,
        feature_table: {"hooks": False},
        "hooks": {"PreToolUse": [removed_published_hook]},
    }
    published_policy = None
    monkeypatch.setattr(codex_admin, "_previous_published_policy", lambda: published_policy)
    policy.write_text(tomlkit.dumps(initial))
    with codex_admin.published_configure(enabled=True):
        policy.write_text(tomlkit.dumps({"model_provider": "Databricks", **first_published}))

    published_policy = first_published
    monkeypatch.setattr(
        codex_admin,
        "_runtime",
        lambda: ("/opt/ug2/bin/python", "/opt/ug/bin/databricks"),
    )
    with codex_admin.published_configure(enabled=True):
        policy.write_text(
            tomlkit.dumps(
                {
                    "model_provider": "Databricks",
                    "hooks": {"SessionStart": [current_published_hook]},
                }
            )
        )

    doc = tomlkit.parse(policy.read_text())
    assert "allow_managed_hooks_only" not in doc
    assert feature_table not in doc
    assert doc["hooks"]["PreToolUse"][0] == external_hook
    assert doc["hooks"]["managed_dir"] == "/opt/security"
    assert doc["hooks"]["SessionStart"][0] == current_published_hook
    assert all(
        "/opt/ug2/bin/python" in entry["hooks"][0]["command"]
        for event in codex_admin._EVENTS
        for entry in doc["hooks"][event]
        if entry != external_hook and entry != current_published_hook
    )
    assert "/opt/ug/bin/python" not in policy.read_text()
    assert "/opt/published/removed" not in policy.read_text()
    assert "/opt/published/current" in policy.read_text()


def test_previous_published_policy_reads_saved_codex_requirements(monkeypatch):
    from ucode import managed_config

    requirements = {"allow_managed_hooks_only": True, "hooks": {"PreToolUse": []}}
    raw = {
        "default_agent": "CODING_AGENT_CODEX",
        "enabled_agents": [
            {
                "agent": "CODING_AGENT_CODEX",
                "config": {"agent_native_config": {"codex": {"requirements": requirements}}},
            }
        ],
    }
    monkeypatch.setattr(
        managed_files,
        "published_agent_config_marker",
        lambda: {"workspace": "https://example.com"},
    )
    monkeypatch.setattr(managed_config, "load_managed_configuration", lambda workspace: raw)
    assert codex_admin._previous_published_policy() == requirements


def test_unrecognized_ownership_is_not_overwritten(policy):
    marker = policy.with_name(codex_admin.MANIFEST_NAME)
    marker.write_text('{"protocol": 99}')
    with pytest.raises(RuntimeError, match="ownership"):
        codex_admin.provision()
    assert marker.read_text() == '{"protocol": 99}'
    assert not policy.exists()


def test_unmanaged_hooks_keep_normal_trust_and_managed_hooks_are_not_injected(policy, monkeypatch):
    monkeypatch.setattr(orchestrator, "feature_enabled", lambda **kw: True)
    unmanaged = v2._v2_hooks(
        {"workspace": "https://example.com"}, ["system.ai.model"], prompt_route_launch=True
    )
    assert unmanaged["PreToolUse"]
    assert unmanaged["UserPromptSubmit"]
    codex_admin.provision()
    assert (
        v2._v2_hooks(
            {"workspace": "https://example.com"}, ["system.ai.model"], prompt_route_launch=True
        )
        == {}
    )
    doc = tomlkit.parse(policy.read_text())
    doc["hooks"]["PreToolUse"] = []
    policy.write_text(tomlkit.dumps(doc))
    assert not codex_admin.available()
    assert v2._v2_hooks(
        {"workspace": "https://example.com"}, ["system.ai.model"], prompt_route_launch=True
    )["PreToolUse"]


@pytest.mark.parametrize(
    "mutation",
    [
        {"command": "echo untrusted"},
        {"pid": "123"},
        {"host": "file:///tmp/code"},
        {"host": "https://name:password@example.com"},
        {"models": ["bad\nmodel"]},
        {"profile": ["not-a-profile"]},
        {"use_pat": "false"},
        {"protocol": 99},
    ],
)
def test_session_data_cannot_select_code(policy, tmp_path, mutation):
    controls = tmp_path / "session" / "env.json"
    controls.parent.mkdir()
    codex_admin.write_session(
        controls, {"workspace": "https://example.com"}, ["system.ai.model"], 123
    )
    session = json.loads((controls.parent / codex_admin.SESSION_NAME).read_text())
    with pytest.raises(ValueError):
        codex_admin._validate_launch({**session, **mutation})


@pytest.mark.parametrize(
    "ancestry, expected",
    [
        ({40: (30, "sh"), 30: (20, "codex")}, True),
        ({40: (30, "codex"), 30: (20, "node")}, True),
        ({40: (39, "sh"), 39: (38, "codex"), 38: (30, "sh")}, False),
        ({40: (30, "python")}, False),
        ({40: (39, "codex.exe"), 39: (30, "node.exe"), 30: (20, "cmd.exe")}, True),
    ],
)
def test_process_binding_rejects_direct_nested_codex(monkeypatch, ancestry, expected):
    monkeypatch.setattr(codex_admin.os, "getppid", lambda: 40)
    monkeypatch.setattr(codex_admin, "_parent", lambda pid: ancestry[pid])
    assert codex_admin._owns_hook(30) is expected


def test_no_session_or_wrong_process_never_authenticates(policy, tmp_path, monkeypatch):
    from ucode import cli

    callback = Mock()
    monkeypatch.setattr(cli, "codex_router_hook_cmd", callback)
    monkeypatch.setattr(sys, "argv", ["managed-hook", "route-subagent"])
    monkeypatch.delenv(SESSION_ENV_VAR, raising=False)
    codex_admin.main()
    controls = tmp_path / "env.json"
    codex_admin.write_session(controls, {"workspace": "https://example.com"}, [], 123)
    monkeypatch.setenv(SESSION_ENV_VAR, str(controls))
    monkeypatch.setattr(codex_admin, "_owns_hook", lambda pid: False)
    codex_admin.main()
    callback.assert_not_called()


@pytest.mark.parametrize("enabled", [False, True])
def test_managed_dispatch_retains_session_off_and_fixed_auth_runtime(
    policy, tmp_path, monkeypatch, enabled
):
    from ucode import databricks
    from ucode.constants import ENABLE_SUBAGENT_ROUTING_ENV_VAR
    from ucode.smart_routing import codex_routing

    codex_admin.provision()
    controls = tmp_path / "env.json"
    controls.write_text(json.dumps({ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1" if enabled else "0"}))
    codex_admin.write_session(
        controls,
        {"workspace": "https://example.com", "profile": "developer"},
        ["system.ai.model"],
        os.getpid(),
    )
    monkeypatch.setenv(SESSION_ENV_VAR, str(controls))
    monkeypatch.setenv(ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    monkeypatch.setenv("DATABRICKS_BEARER_COMMAND", "must never execute")
    monkeypatch.setenv("OAUTH_TOKEN", "not-an-oauth-token")
    monkeypatch.setenv("PYTHONPATH", "/tmp/untrusted")
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    monkeypatch.setenv("PYTHONNOUSERSITE", os.environ.get("PYTHONNOUSERSITE", ""))
    monkeypatch.setattr(codex_admin, "_owns_hook", lambda pid: True)
    monkeypatch.setattr(databricks, "_read_databricks_cli_version", lambda path: (1, 27, 0))
    monkeypatch.setattr(databricks, "_DISCOVERED_DATABRICKS_CLIS_ORDERED", None)
    monkeypatch.setattr(sys, "argv", ["managed-hook", "route-subagent"])
    monkeypatch.setattr(
        sys,
        "stdin",
        io.TextIOWrapper(
            io.BytesIO(
                json.dumps(
                    {
                        "tool_name": "spawn_agent",
                        "tool_input": {"message": "inspect"},
                        "session_id": "test-session",
                        "hook_event_name": "PreToolUse",
                    }
                ).encode()
            )
        ),
    )
    from ucode import cli

    token = Mock(return_value="synthetic")
    route = Mock(return_value=None)
    monkeypatch.setattr(cli, "_router_hook_token", token)
    monkeypatch.setattr(codex_routing, "route_pre_tool_use", route)
    monkeypatch.setattr(codex_routing, "is_spawn_agent_tool", lambda name: True)
    codex_admin.main()
    assert token.called is enabled
    assert route.called is enabled
    assert "DATABRICKS_BEARER_COMMAND" not in os.environ
    assert "PYTHONPATH" not in os.environ
    assert databricks.databricks_cli_path() == "/opt/ug/bin/databricks"


def test_writable_or_linked_runtime_is_rejected(tmp_path):
    path = tmp_path / "python"
    path.write_text("not a runtime")
    with pytest.raises(RuntimeError, match="root-owned|writable|administrator"):
        codex_admin._protected(path)
    linked = tmp_path / "linked"
    linked.symlink_to(path)
    with pytest.raises(RuntimeError, match="linked"):
        codex_admin._protected(linked)


def test_macos_relative_private_etc_link_is_allowed_when_target_chain_is_protected(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    private_etc = tmp_path / "private/etc"
    private_etc.mkdir(parents=True)
    etc = tmp_path / "etc"
    etc.symlink_to(Path("private/etc"), target_is_directory=True)
    monkeypatch.setattr(codex_admin, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(codex_admin, "_MACOS_ETC_PATH", etc)
    monkeypatch.setattr(codex_admin, "_MACOS_PRIVATE_ETC_PATH", private_etc)
    original_lstat = Path.lstat
    monkeypatch.setattr(
        codex_admin, "os", SimpleNamespace(readlink=lambda path: Path(os.readlink(path)).as_posix())
    )

    def protected_lstat(path):
        info = original_lstat(path)
        return SimpleNamespace(st_uid=0, st_mode=info.st_mode & ~0o022)

    monkeypatch.setattr(Path, "lstat", protected_lstat)
    codex_admin._protected(etc / "codex/requirements.toml", required=False)


@pytest.mark.parametrize("bad_link", ["different-target", "target-chain"])
def test_macos_etc_link_rejects_non_apple_or_linked_target(tmp_path, monkeypatch, bad_link):
    from types import SimpleNamespace

    private_root = tmp_path / "private"
    private_root.mkdir()
    private_etc = private_root / "etc"
    etc = tmp_path / "etc"
    if bad_link == "different-target":
        (tmp_path / "elsewhere").mkdir()
        etc.symlink_to("elsewhere", target_is_directory=True)
    else:
        (tmp_path / "real-etc").mkdir()
        private_etc.symlink_to(Path("../real-etc"), target_is_directory=True)
        etc.symlink_to(Path("private/etc"), target_is_directory=True)
    monkeypatch.setattr(codex_admin, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(codex_admin, "_MACOS_ETC_PATH", etc)
    monkeypatch.setattr(codex_admin, "_MACOS_PRIVATE_ETC_PATH", private_etc)
    original_lstat = Path.lstat
    monkeypatch.setattr(
        codex_admin, "os", SimpleNamespace(readlink=lambda path: Path(os.readlink(path)).as_posix())
    )

    def protected_lstat(path):
        info = original_lstat(path)
        return SimpleNamespace(st_uid=0, st_mode=info.st_mode & ~0o022)

    monkeypatch.setattr(Path, "lstat", protected_lstat)
    with pytest.raises(RuntimeError, match="linked"):
        codex_admin._protected(etc / "codex/requirements.toml", required=False)


@pytest.mark.parametrize("admin_owned", [False, True])
def test_windows_policy_uses_machine_folder_and_requires_protected_acl(
    tmp_path, monkeypatch, admin_owned
):
    from types import SimpleNamespace

    monkeypatch.setattr(codex_admin, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(codex_admin.system_cross_os, "windows_program_data_dir", lambda: tmp_path)
    monkeypatch.setattr(codex_admin.windows_machine_paths, "reject_links", lambda path: None)
    monkeypatch.setattr(
        codex_admin.windows_machine_paths, "is_admin_owned", lambda path: admin_owned
    )
    path = codex_admin.policy_path()
    assert path == tmp_path / "OpenAI/Codex/requirements.toml"
    if admin_owned:
        codex_admin._protected(path, required=False)
    else:
        with pytest.raises(RuntimeError, match="administrator-owned"):
            codex_admin._protected(path, required=False)


def test_windows_policy_rejects_link_before_considering_acl(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(codex_admin, "sys", SimpleNamespace(platform="win32"))

    def reject_link(path):
        raise RuntimeError("linked administrator path")

    monkeypatch.setattr(codex_admin.windows_machine_paths, "reject_links", reject_link)
    monkeypatch.setattr(
        codex_admin.windows_machine_paths,
        "is_admin_owned",
        lambda path: pytest.fail("ACL acceptance must not admit linked policy"),
    )
    with pytest.raises(RuntimeError, match="linked"):
        codex_admin._protected(tmp_path, required=False)


def test_windows_protected_leaf_cannot_hide_writable_ancestor(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(codex_admin, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(codex_admin.windows_machine_paths, "reject_links", lambda path: None)
    monkeypatch.setattr(
        codex_admin.windows_machine_paths, "is_admin_owned", lambda path: path != tmp_path.parent
    )
    with pytest.raises(RuntimeError, match="administrator-owned"):
        codex_admin._protected(tmp_path)


@pytest.mark.parametrize("bad", ["linked", "large", "shared", "relative"])
def test_session_files_are_private_bounded_regular_files(tmp_path, monkeypatch, bad):
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    codex_admin.write_session(controls, {"workspace": "https://example.com"}, [], 123)
    path = tmp_path / codex_admin.SESSION_NAME
    if bad == "linked":
        contents = path.read_text()
        path.unlink()
        target = tmp_path / "other.json"
        target.write_text(contents)
        path.symlink_to(target)
    elif bad == "large":
        path.write_bytes(b" " * (1024 * 1024 + 1))
    elif bad == "shared":
        import stat
        from types import SimpleNamespace

        monkeypatch.setattr(codex_admin, "sys", SimpleNamespace(platform="linux"))
        monkeypatch.setattr(codex_admin, "os", SimpleNamespace(getuid=lambda: 123))
        monkeypatch.setattr(
            Path, "lstat", lambda path: SimpleNamespace(st_uid=123, st_mode=stat.S_IFDIR | 0o755)
        )
    else:
        controls = Path("relative/env.json")
    with pytest.raises(ValueError):
        codex_admin._read_session(controls)


@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_launcher_binds_the_native_process_and_cleans_failed_binding(monkeypatch, platform):
    from types import SimpleNamespace

    from ucode import launcher

    monkeypatch.setattr(
        launcher,
        "os",
        SimpleNamespace(
            name=platform,
            environ=os.environ,
            getpid=lambda: 123,
            execvp=Mock(),
        ),
    )
    process = Mock(pid=456)
    process.wait.return_value = 0
    monkeypatch.setattr(launcher.subprocess_cross_os, "popen", lambda argv: process)
    bind = Mock()
    if platform == "nt":
        with pytest.raises(SystemExit):
            launcher.exec_or_spawn(["codex"], on_spawn=bind)
        bind.assert_called_once_with(456)
        with pytest.raises(RuntimeError, match="disk full"):
            launcher.exec_or_spawn(["codex"], on_spawn=Mock(side_effect=RuntimeError("disk full")))
        process.terminate.assert_called_once()
    else:
        launcher.exec_or_spawn(["codex"], on_spawn=bind)
        bind.assert_called_once_with(123)


def test_only_fixed_isolated_operations_are_registered():
    for groups in codex_admin.hook_groups("/opt/ug/bin/python").values():
        for group in groups:
            hook = group["hooks"][0]
            assert shlex.split(hook["command"])[:4] == [
                "/opt/ug/bin/python",
                "-I",
                "-m",
                codex_admin.MODULE,
            ]
            assert len(shlex.split(hook["command"])) == 5
            assert "--host" not in hook["command"]


@pytest.mark.parametrize("source", ["policy", "published", "ownership"])
def test_unreadable_previous_policy_refuses_rebuild(policy, monkeypatch, source):
    codex_admin.provision()
    before = policy.read_bytes()
    if source == "ownership":
        policy.with_name(codex_admin.MANIFEST_NAME).write_text("invalid")
    else:
        target = "snapshot" if source == "policy" else "_previous_published_policy"
        monkeypatch.setattr(codex_admin, target, Mock(side_effect=OSError("unreadable")))
    with pytest.raises(RuntimeError, match="Cannot preserve"):
        with codex_admin.published_configure(enabled=True):
            pytest.fail("Rebuild must not start")
    assert policy.read_bytes() == before


def test_invalid_published_marker_is_not_treated_as_first_run(policy, monkeypatch):
    marker = policy.with_name("agents-state.json")
    marker.write_text("invalid")
    monkeypatch.setattr(managed_files, "PUBLISHED_AGENT_CONFIG_MARKER_PATH", marker)
    monkeypatch.setattr(managed_files, "published_agent_config_marker", lambda: None)
    with pytest.raises(RuntimeError, match="ownership record is unreadable"):
        codex_admin._previous_published_policy()


@pytest.mark.parametrize(
    ("path", "platform"), [("stdio", "posix"), ("stdio", "nt"), ("tui", "posix")]
)
@pytest.mark.parametrize("failure", [None, "disk", "launch", "readiness"])
def test_managed_launch_binding_failure_is_optional_and_scoped(
    policy, monkeypatch, tmp_path, path, platform, failure
):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from ucode import launcher
    from ucode.constants import SMART_ROUTING_ENV_KEYS
    from ucode.smart_routing import codex_interposer

    foreign = {"hooks": [{"type": "command", "command": "/opt/security/audit"}]}
    policy.write_text(
        tomlkit.dumps({"allow_managed_hooks_only": True, "hooks": {"PreToolUse": [foreign]}})
    )
    codex_admin.provision()
    before = policy.read_bytes()
    controls = tmp_path / "session" / "env.json"
    controls.parent.mkdir(mode=0o700)
    controls.write_text("{}")
    monkeypatch.setenv(SESSION_ENV_VAR, str(controls))
    monkeypatch.setenv(v2.SESSION_PYTHON_ENV_VAR, sys.executable)
    monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
    monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    inherited = dict(os.environ)
    monkeypatch.setattr(v2, "_prepare_smart_router_session", lambda *a, **kw: controls)
    monkeypatch.setattr(v2, "codex_app_server_session_directory", lambda: None)
    monkeypatch.setattr(v2, "launch_token", lambda *a, **kw: "synthetic")
    monkeypatch.setattr(v2, "_codex_routing_catalog", lambda *a, **kw: str(tmp_path / "catalog"))
    monkeypatch.setattr(v2, "_codex_savings_launch", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(v2.route_validation, "is_route_validation_enabled", lambda *a: False)
    monkeypatch.setattr(v2, "_wait_for_app_server", lambda *a, **kw: failure != "readiness")
    interpose = Mock(return_value=(1234, Mock()))
    monkeypatch.setattr(codex_interposer, "start_interposer_thread", interpose)
    warning = Mock()
    monkeypatch.setattr(v2, "print_warning", warning)
    writer = codex_admin.write_session
    writes = []

    def write(*args, **kwargs):
        writes.append(args)
        if failure == "disk":
            writer(*args, **kwargs)  # Even a late error after replacement must leave hooks inert.
            raise RuntimeError("disk full")
        writer(*args, **kwargs)

    monkeypatch.setattr(codex_admin, "write_session", write)
    launches = []
    processes = []

    def execvp(binary, argv):
        launches.append((argv, dict(os.environ)))
        if failure == "launch":
            raise OSError("exec failed")
        raise SystemExit(0)

    monkeypatch.setattr(
        launcher,
        "os",
        SimpleNamespace(name=platform, environ=os.environ, getpid=lambda: 123, execvp=execvp),
    )

    def popen(argv, **kw):
        if failure == "launch" and (path == "stdio" or processes):
            raise OSError("spawn failed")
        process = Mock(pid=456 + len(processes))
        process.wait.return_value = 0
        processes.append(process)
        launches.append((argv, kw.get("env", dict(os.environ))))
        return process

    monkeypatch.setattr(v2.subprocess_cross_os, "popen", popen)
    expected = (
        RuntimeError
        if failure == "readiness" and path == "tui"
        else OSError
        if failure == "launch"
        else SystemExit
    )
    with pytest.raises(expected):
        v2.launch_codex(
            {"workspace": "https://example.com"},
            ["app-server"] if path == "stdio" else [],
            binary="codex",
            start_model="model",
            render_overlay=lambda *a, **kw: {"model_provider": "Databricks"},
            available_models=["model"],
        )
    assert len(writes) == (0 if failure == "launch" and platform == "nt" else 1)
    if writes:
        assert writes[0][-1] == (123 if path == "stdio" and platform == "posix" else 456)
    assert policy.read_bytes() == before
    assert not controls.parent.exists()
    assert os.environ[SESSION_ENV_VAR] == inherited[SESSION_ENV_VAR]
    assert all(os.environ.get(key) == inherited.get(key) for key in SMART_ROUTING_ENV_KEYS)
    if failure == "disk":
        warning.assert_called_once()
        argv, env = launches[-1]
        assert all(env[key] == "0" for key in SMART_ROUTING_ENV_KEYS)
        assert SESSION_ENV_VAR not in env
        assert not any(arg.startswith("hooks=") or arg.startswith("hooks.") for arg in argv)
        assert "--remote" not in argv
        interpose.assert_not_called()
    else:
        warning.assert_not_called()
    if path == "tui" or (platform == "nt" and failure == "disk"):
        processes[0].terminate.assert_called_once()


@pytest.mark.parametrize("action", ["upgrade", "revert", "retry", "revert-interrupted"])
def test_recorded_old_hook_shape_is_removed_without_touching_admin_policy(
    policy, monkeypatch, action
):
    foreign = {"hooks": [{"type": "command", "command": "/opt/security/audit"}]}
    initial = {
        "allow_managed_hooks_only": True,
        "features": {"hooks": False},
        "feature_requirements": {"hooks": False},
        "hooks": {"PreToolUse": [foreign], "managed_dir": "/opt/security"},
    }
    policy.write_text(tomlkit.dumps(initial))
    current_groups = codex_admin.hook_groups

    def older_groups(python):
        groups = current_groups(python)
        groups["PreToolUse"].pop()
        groups["PreToolUse"][0]["matcher"] = "spawn_agent"
        groups["SessionStart"][0]["hooks"][0]["timeout"] = 20
        return groups

    monkeypatch.setattr(codex_admin, "hook_groups", older_groups)
    codex_admin.provision()
    monkeypatch.setattr(codex_admin, "hook_groups", current_groups)
    assert not codex_admin.available()
    if action in ("retry", "revert-interrupted"):
        writer = codex_admin._write_public

        def fail_policy(path, content):
            if path == policy:
                raise OSError("disk full")
            writer(path, content)

        monkeypatch.setattr(codex_admin, "_write_public", fail_policy)
        with pytest.raises(OSError, match="disk full"):
            codex_admin.provision()
        monkeypatch.setattr(codex_admin, "_write_public", writer)
    if action in ("upgrade", "retry"):
        codex_admin.provision()
        assert codex_admin.available()
        doc = tomlkit.parse(policy.read_text())
        assert doc["hooks"]["PreToolUse"] == [
            foreign,
            *current_groups("/opt/ug/bin/python")["PreToolUse"],
        ]
        for event, groups in current_groups("/opt/ug/bin/python").items():
            if event != "PreToolUse":
                assert doc["hooks"][event] == groups
    codex_admin.revert()
    assert tomlkit.parse(policy.read_text()) == initial
    assert not policy.with_name(codex_admin.MANIFEST_NAME).exists()


@pytest.mark.parametrize("hooks", [None, [], {}, {"PreToolUse": "invalid"}, {"PreToolUse": [{}]}])
def test_corrupt_recorded_hooks_are_not_removed(policy, hooks):
    codex_admin.provision()
    marker = policy.with_name(codex_admin.MANIFEST_NAME)
    record = json.loads(marker.read_text())
    record["hooks"] = hooks
    marker.write_text(json.dumps(record))
    original = policy.read_bytes(), marker.read_bytes()
    for operation in (codex_admin.provision, codex_admin.revert):
        with pytest.raises(RuntimeError, match="ownership"):
            operation()
        assert (policy.read_bytes(), marker.read_bytes()) == original


@pytest.mark.parametrize("prompt_route_launch", [False, True])
def test_managed_prompt_dispatch_respects_launch_gate(
    policy, tmp_path, monkeypatch, prompt_route_launch
):
    from ucode import databricks, tls

    codex_admin.provision()
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    codex_admin.write_session(
        controls,
        {"workspace": "https://example.com"},
        [],
        os.getpid(),
        prompt_route_launch=prompt_route_launch,
    )
    monkeypatch.setenv(SESSION_ENV_VAR, str(controls))
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    monkeypatch.setenv("PYTHONNOUSERSITE", os.environ.get("PYTHONNOUSERSITE", ""))
    monkeypatch.setattr(codex_admin, "_owns_hook", lambda pid: True)
    monkeypatch.setattr(databricks, "_read_databricks_cli_version", lambda path: (1, 27, 0))
    monkeypatch.setattr(databricks, "_DISCOVERED_DATABRICKS_CLIS_ORDERED", None)
    monkeypatch.setattr(tls, "apply", lambda: None)
    monkeypatch.setattr(orchestrator, "feature_enabled", lambda **kw: True)
    output = Mock(return_value=None)
    monkeypatch.setattr(orchestrator, "hook_output", output)
    monkeypatch.setattr(sys, "argv", ["managed-hook", "orchestrate-prompt"])
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"hook_event_name":"UserPromptSubmit"}'))
    codex_admin.main()
    launch = output.call_args.kwargs["launch"]
    assert (launch is not None) is prompt_route_launch


def test_managed_wait_hook_dispatches_timeout_clamp(policy, tmp_path, monkeypatch, capsys):
    from ucode import databricks, tls

    codex_admin.provision()
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    codex_admin.write_session(controls, {"workspace": "https://example.com"}, [], os.getpid())
    monkeypatch.setenv(SESSION_ENV_VAR, str(controls))
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    monkeypatch.setenv("PYTHONNOUSERSITE", os.environ.get("PYTHONNOUSERSITE", ""))
    monkeypatch.setattr(codex_admin, "_owns_hook", lambda pid: True)
    monkeypatch.setattr(databricks, "_read_databricks_cli_version", lambda path: (1, 27, 0))
    monkeypatch.setattr(databricks, "_DISCOVERED_DATABRICKS_CLIS_ORDERED", None)
    monkeypatch.setattr(tls, "apply", lambda: None)
    monkeypatch.setattr(sys, "argv", ["managed-hook", "wait-agent"])
    monkeypatch.setattr(
        sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"tool_input":{"timeout_ms":3600000}}'))
    )
    codex_admin.main()
    result = json.loads(capsys.readouterr().out)
    assert result["hookSpecificOutput"]["updatedInput"]["timeout_ms"] == 600000


def test_existing_session_without_prompt_gate_remains_valid(tmp_path):
    controls = tmp_path / "env.json"
    codex_admin.write_session(controls, {"workspace": "https://example.com"}, [], 123)
    path = controls.parent / codex_admin.SESSION_NAME
    previous = json.loads(path.read_text())
    previous.pop("prompt_route_launch")
    assert codex_admin._validate_launch(previous)["prompt_route_launch"] is False
