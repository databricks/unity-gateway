"""ug's Claude header mod: install beside the managed file, enable it there, and revert it."""

import ast
import copy
import json
import re
import shutil
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ucode import managed_files
from ucode.agents import LaunchOptions, claude
from ucode.managed_files import CLAUDE_HEADER_MOD_FILES, CLAUDE_HEADER_MOD_ROOTS, OS

WS = "https://example.cloud.databricks.com"
_REAL_WINDOWS_REPLACE = managed_files._windows_replace
_REAL_MANAGED_WRITES_ALLOWED = managed_files.managed_writes_allowed


def _managed_env(tmp_path, monkeypatch, managed_doc=None):
    """Real reconcile flow, with privileged writes landing in ``tmp_path`` and counted."""
    managed_path = tmp_path / "managed-settings.json"
    if managed_doc is not None:
        managed_path.write_text(json.dumps(managed_doc), encoding="utf-8")
    root = tmp_path / "ucode-plugins"
    backup_dir = tmp_path / "managed-backups"
    writes: list[str] = []
    monkeypatch.setattr(managed_files, "managed_files_supported", lambda: True)
    monkeypatch.setattr(managed_files, "current_os", lambda: OS.LINUX)
    monkeypatch.setattr(managed_files, "MANAGED_BACKUP_DIR", backup_dir)
    monkeypatch.setattr(managed_files, "MANAGED_BACKUP_MANIFEST_PATH", backup_dir / "manifest.json")

    def _write(target, text):
        writes.append(str(target))
        target.parent.mkdir(parents=True, exist_ok=True)
        # Exact bytes: write_text would turn "\n" into CRLF on Windows and defeat the byte compare.
        target.write_bytes(text.encode("utf-8"))

    monkeypatch.setattr(managed_files, "_sudo_replace", _write)
    monkeypatch.setattr(managed_files, "_sudo_remove", lambda path: path.unlink())
    monkeypatch.setattr(claude, "remove_privileged_tree", shutil.rmtree)
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed_path)
    monkeypatch.setattr(claude, "claude_header_mod_root", lambda: root)
    monkeypatch.setattr(claude, "managed_writes_allowed", lambda **_kwargs: True)
    monkeypatch.setattr(managed_files.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(claude, "backup_existing_file", lambda *a, **kw: True)
    monkeypatch.setattr(claude, "save_state", lambda state: None)
    monkeypatch.setattr(claude, "ug_version", lambda: "1.0")
    monkeypatch.setattr(claude, "agent_version", lambda _binary: "2.0")
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "ucode-settings.json")
    monkeypatch.setattr(
        claude, "refresh_managed_config", lambda *a, **kw: SimpleNamespace(manifest={"claude": {}})
    )
    # As `ug configure` runs it.
    monkeypatch.setattr(claude, "_explicit_configure", True)
    monkeypatch.delenv("UG_HEADERS", raising=False)
    return managed_path, root, writes


@pytest.mark.parametrize("routing", ["0", "1"], ids=["routing-off", "routing-on"])
def test_configure_installs_and_enables_mod_then_stays_put(tmp_path, monkeypatch, routing):
    managed_path, root, writes = _managed_env(tmp_path, monkeypatch)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", routing)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")
    state = {"workspace": WS, "codex_models": []}

    claude.write_tool_config(state, "databricks-claude-sonnet-4")

    for path, text in claude.managed_mod_files(root).items():
        assert path.read_text() == text
    doc = json.loads(managed_path.read_text())
    assert doc["extraKnownMarketplaces"]["ucode-managed"] == {
        "source": {"source": "directory", "path": str(root)}
    }
    assert doc["enabledPlugins"] == {
        "ug-headers@ucode-managed": True,
        "ug-smart-router-recipe@ucode-managed": True,
    }
    # The guard is the default `prependPlugins` list, which naming the mods there must keep.
    assert doc["prependPlugins"] == ["ug-headers@ucode-managed", "sec-default@builtin"]
    assert doc["appendPlugins"] == [claude.CLAUDE_ROUTER_MOD_ID]
    assert claude.header_mod_active()
    assert claude.header_mod_active(require_current=True)

    count = len(writes)
    claude.write_tool_config(state, "databricks-claude-sonnet-4")
    assert len(writes) == count  # unchanged files are never rewritten through sudo


def test_nonfixed_relay_configure_installs_only_managed_mods(tmp_path, monkeypatch):
    original = {"env": {"ADMIN_SETTING": "keep"}, "enabledPlugins": {"other@admin": True}}
    path, root, writes = _managed_env(tmp_path, monkeypatch, original)
    state = {"workspace": WS, "codex_models": []}
    monkeypatch.setattr(claude, "relayed_proxy_base_url", lambda state: "http://127.0.0.1:9999")

    claude.write_tool_config(state, "system.ai.model", relayed=True)

    for mod_path, text in claude.managed_mod_files(root).items():
        assert mod_path.read_text() == text
    settings = json.loads(path.read_text())
    assert settings["env"] == original["env"]
    assert settings["parentSettingsBehavior"] == "merge"
    assert "apiKeyHelper" not in settings
    assert "modelPicker" not in settings
    assert settings["enabledPlugins"] == {
        "other@admin": True,
        "ug-headers@ucode-managed": True,
        "ug-smart-router-recipe@ucode-managed": True,
    }
    assert settings["extraKnownMarketplaces"]["ucode-managed"]["source"]["path"] == str(root)
    assert settings["prependPlugins"] == ["ug-headers@ucode-managed", "sec-default@builtin"]
    assert settings["appendPlugins"] == [claude.CLAUDE_ROUTER_MOD_ID]
    assert state["managed_file_fingerprints"]["claude"]["scope"] == "relay-compatible"
    original_bytes = path.read_bytes()
    previous_writes = writes.copy()
    claude.write_tool_config(state, "system.ai.model", relayed=True)
    assert path.read_bytes() == original_bytes
    assert writes == previous_writes
    assert root.is_dir()
    assert state["managed_file_fingerprints"]["claude"]["scope"] == "relay-compatible"

    settings["env"]["ADMIN_SETTING"] = "changed"
    settings["prependPlugins"].append("new@admin")
    path.write_text(json.dumps(settings), encoding="utf-8")
    claude.revert_managed_settings()
    restored = json.loads(path.read_text())
    assert restored["env"] == {"ADMIN_SETTING": "changed"}
    assert restored["enabledPlugins"] == original["enabledPlugins"]
    assert "parentSettingsBehavior" not in restored
    assert restored["prependPlugins"] == ["sec-default@builtin", "new@admin"]
    assert not restored.get("appendPlugins")
    assert not root.exists()


def test_nonfixed_relay_new_policy_merges_parent_and_revert_removes_it(tmp_path, monkeypatch):
    path, root, _ = _managed_env(tmp_path, monkeypatch)
    monkeypatch.setattr(claude, "relayed_proxy_base_url", lambda state: "http://127.0.0.1:9999")

    claude.write_tool_config({"workspace": WS, "codex_models": []}, "system.ai.model", relayed=True)

    settings = json.loads(path.read_text())
    assert settings == {
        "parentSettingsBehavior": "merge",
        "enabledPlugins": {
            "ug-headers@ucode-managed": True,
            "ug-smart-router-recipe@ucode-managed": True,
        },
        "extraKnownMarketplaces": {
            "ucode-managed": {"source": {"source": "directory", "path": str(root)}}
        },
        "prependPlugins": ["ug-headers@ucode-managed", "sec-default@builtin"],
        "appendPlugins": [claude.CLAUDE_ROUTER_MOD_ID],
    }
    claude.revert_managed_settings()
    assert not path.exists()
    assert not root.exists()


@pytest.mark.parametrize(
    ("original", "parent_behavior"),
    [
        (b'{ "parentSettingsBehavior" : "replace", "other" : true }\n', "replace"),
        (b'{ "other" : true }\n', "merge"),
    ],
    ids=["admin-parent", "no-parent"],
)
def test_nonfixed_relay_preserves_parent_policy_and_restores_original_bytes(
    tmp_path, monkeypatch, original, parent_behavior
):
    path, root, _ = _managed_env(tmp_path, monkeypatch, {})
    path.write_bytes(original)
    monkeypatch.setattr(claude, "relayed_proxy_base_url", lambda state: "http://127.0.0.1:9999")

    claude.write_tool_config({"workspace": WS, "codex_models": []}, "system.ai.model", relayed=True)

    assert json.loads(path.read_text())["parentSettingsBehavior"] == parent_behavior
    claude.revert_managed_settings()
    assert path.read_bytes() == original
    assert not root.exists()


def test_nonfixed_relay_headless_repair_merges_parent(tmp_path, monkeypatch):
    path, _root, _ = _managed_env(tmp_path, monkeypatch, {"permissions": {"allow": ["Read"]}})
    monkeypatch.setattr(
        claude, "managed_writes_allowed", lambda *, repair_existing=False: repair_existing
    )
    monkeypatch.setattr(claude, "relayed_proxy_base_url", lambda state: "http://127.0.0.1:9999")

    claude.write_tool_config({"workspace": WS, "codex_models": []}, "system.ai.model", relayed=True)

    settings = json.loads(path.read_text())
    assert settings["parentSettingsBehavior"] == "merge"
    assert settings["enabledPlugins"]["ug-smart-router-recipe@ucode-managed"] is True
    assert settings["permissions"] == {"allow": ["Read"]}
    assert "env" not in settings
    assert "apiKeyHelper" not in settings


@pytest.mark.parametrize("may_write", [True, False], ids=["writable", "headless"])
@pytest.mark.parametrize("existing_policy", [True, False], ids=["existing-policy", "absent-policy"])
def test_nonfixed_relay_failed_install_preserves_policy(
    tmp_path, monkeypatch, may_write, existing_policy
):
    original = {"enabledPlugins": {"other@admin": True}} if existing_policy else None
    path, root, writes = _managed_env(tmp_path, monkeypatch, original)
    monkeypatch.setattr(claude, "_install_header_mod", lambda *args, **kwargs: False)
    monkeypatch.setattr(claude, "managed_writes_allowed", lambda **kwargs: may_write)
    monkeypatch.setattr(claude, "relayed_proxy_base_url", lambda state: "http://127.0.0.1:9999")
    state = {"workspace": WS, "codex_models": []}

    claude.write_tool_config(state, "system.ai.model", relayed=True)

    if existing_policy:
        assert json.loads(path.read_text()) == original
    else:
        assert not path.exists()
    assert not root.exists()
    assert not writes
    assert state["managed_file_fingerprints"]["claude"]["scope"] == "relay-compatible"


@pytest.mark.parametrize(
    ("may_write", "parent_present"),
    [(False, True), (True, False), (False, False)],
    ids=["headless-current", "writable-parent-absent", "headless-parent-absent"],
)
def test_nonfixed_relay_current_settings_are_not_rewritten(
    tmp_path, monkeypatch, may_write, parent_present
):
    path, root, writes = _managed_env(tmp_path, monkeypatch)
    monkeypatch.setattr(claude, "relayed_proxy_base_url", lambda state: "http://127.0.0.1:9999")
    state = {"workspace": WS, "codex_models": []}
    claude.write_tool_config(state, "system.ai.model", relayed=True)
    if not parent_present:
        settings = json.loads(path.read_text())
        del settings["parentSettingsBehavior"]
        path.write_text(json.dumps(settings), encoding="utf-8")
    existing = path.read_bytes()
    previous_writes = writes.copy()
    monkeypatch.setattr(claude, "managed_writes_allowed", lambda **kwargs: may_write)

    claude.write_tool_config(state, "system.ai.model", relayed=True)

    assert path.read_bytes() == existing
    assert writes == previous_writes
    assert root.is_dir()
    assert state["managed_file_fingerprints"]["claude"]["scope"] == "relay-compatible"


@pytest.mark.parametrize("skip", ["launch", "user", "skip-os", "dry-run", "preserve-sessions"])
def test_nonfixed_relay_does_not_write_when_skipped(tmp_path, monkeypatch, skip):
    path, root, writes = _managed_env(tmp_path, monkeypatch)
    monkeypatch.setattr(claude, "relayed_proxy_base_url", lambda state: "http://127.0.0.1:9999")
    if skip == "launch":
        monkeypatch.setattr(claude, "_explicit_configure", False)
    elif skip == "user":
        monkeypatch.setattr(managed_files, "_config_scope", "user")
    elif skip == "skip-os":
        monkeypatch.setenv("UG_SKIP_OS_SETTINGS", "1")
    elif skip == "dry-run":
        monkeypatch.setattr(claude, "is_dry_run", lambda: True)
        monkeypatch.setattr(managed_files, "is_dry_run", lambda: True)
    else:
        monkeypatch.setattr(claude, "preserve_sessions", lambda: True)

    claude.write_tool_config({"workspace": WS, "codex_models": []}, "system.ai.model", relayed=True)

    assert not path.exists()
    assert not root.exists()
    assert not writes


def test_nonfixed_relay_auth_conflict_precedes_mod_install(tmp_path, monkeypatch):
    path, root, writes = _managed_env(tmp_path, monkeypatch, {"apiKeyHelper": "foreign-helper"})
    monkeypatch.setattr(claude, "relayed_proxy_base_url", lambda state: "http://127.0.0.1:9999")
    with pytest.raises(RuntimeError, match="enterprise managed settings"):
        claude.write_tool_config(
            {"workspace": WS, "codex_models": []}, "system.ai.model", relayed=True
        )
    assert json.loads(path.read_text()) == {"apiKeyHelper": "foreign-helper"}
    assert not root.exists()
    assert not writes


def test_launch_never_installs_or_enables_the_mod(tmp_path, monkeypatch):
    managed_path, root, writes = _managed_env(tmp_path, monkeypatch)
    monkeypatch.setattr(claude, "_explicit_configure", False)
    state = {"workspace": WS, "codex_models": []}

    claude.write_tool_config(state, "databricks-claude-sonnet-4")
    assert not root.exists()
    assert "enabledPlugins" not in json.loads(managed_path.read_text())

    # Headers alone don't make a launch write root-owned files.
    monkeypatch.setenv("UG_HEADERS", "x-databricks-traffic-id: testenv://liteswap/unit")
    count = len(writes)
    claude.write_tool_config(state, "databricks-claude-sonnet-4")
    assert not root.exists()
    assert "enabledPlugins" not in json.loads(managed_path.read_text())
    assert len(writes) == count
    assert not claude.header_mod_active()


def test_launch_leaves_a_stale_mod_alone_and_reads_it_as_inactive(tmp_path, monkeypatch):
    managed_path, root, writes = _managed_env(tmp_path, monkeypatch)
    state = {"workspace": WS, "codex_models": []}
    claude.write_tool_config(state, "databricks-claude-sonnet-4")
    assert claude.header_mod_active()

    # A ug upgrade changes register.ts; a launch must not rewrite the root-owned copy.
    register = root / "ug-headers/hooks/register.ts"
    register.write_text("// old version\n", encoding="utf-8")
    monkeypatch.setattr(claude, "_explicit_configure", False)
    monkeypatch.setenv("UG_HEADERS", "x-databricks-traffic-id: testenv://liteswap/unit")
    count = len(writes)
    claude.write_tool_config(state, "databricks-claude-sonnet-4")
    assert register.read_text(encoding="utf-8") == "// old version\n"
    assert len(writes) == count
    assert not claude.header_mod_active()

    # Configure upgrades it.
    monkeypatch.setattr(claude, "_explicit_configure", True)
    claude.write_tool_config(state, "databricks-claude-sonnet-4")
    assert claude.header_mod_active()


def test_admin_prepend_list_is_kept_and_revert_restores_it(tmp_path, monkeypatch):
    original = {"prependPlugins": ["acme-guard@acme"], "appendPlugins": ["later@market"]}
    managed_path, _root, _writes = _managed_env(tmp_path, monkeypatch, original)

    claude.write_tool_config({"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4")
    doc = json.loads(managed_path.read_text())
    assert doc["prependPlugins"] == ["ug-headers@ucode-managed", "acme-guard@acme"]
    assert doc["appendPlugins"] == ["later@market", claude.CLAUDE_ROUTER_MOD_ID]

    claude.revert_managed_settings()
    assert json.loads(managed_path.read_text()) == original


def test_mod_entries_never_count_as_conflicts():
    existing = {"prependPlugins": ["acme-guard@acme"], "enabledPlugins": {"x@y": True}}
    desired = claude._enable_header_mod(copy.deepcopy(existing), CLAUDE_HEADER_MOD_ROOTS[OS.LINUX])
    assert (
        claude._managed_settings_conflicts(existing, desired, claude.CLAUDE_HEADER_MOD_PATHS) == []
    )


def test_plain_launch_does_not_reorder_the_managed_file(tmp_path, monkeypatch):
    managed_path, _root, writes = _managed_env(tmp_path, monkeypatch, {})
    state = {"workspace": WS, "codex_models": []}
    claude.write_tool_config(state, "databricks-claude-sonnet-4")
    original = [claude.CLAUDE_ROUTER_MOD_ID, "admin@market"]
    settings = json.loads(managed_path.read_text())
    settings["appendPlugins"] = original
    managed_path.write_text(json.dumps(settings))
    writes.clear()
    monkeypatch.setattr(claude, "_explicit_configure", False)
    claude.write_tool_config(state, "databricks-claude-sonnet-4")
    assert json.loads(managed_path.read_text())["appendPlugins"] == original
    assert not writes


def test_mod_files_are_on_the_sudo_allowlist():
    for os_family, root in CLAUDE_HEADER_MOD_ROOTS.items():
        files = set(claude.managed_mod_files(root))
        assert files == {root / name for name in CLAUDE_HEADER_MOD_FILES}
        assert files <= managed_files._SUDO_REPLACE_TARGETS[os_family]


def test_unreadable_mod_folder_reads_as_inactive(tmp_path, monkeypatch):
    # A folder the user can't enter (an earlier install under umask 027) must warn, not crash.
    monkeypatch.setattr(claude, "claude_header_mod_root", lambda: tmp_path)
    managed = tmp_path / "managed.json"
    managed.write_text(json.dumps({"enabledPlugins": {claude.CLAUDE_HEADER_MOD_ID: True}}))
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed)

    def denied(self):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(claude.Path, "is_file", denied)
    assert claude.header_mod_active() is False


def test_non_utf8_managed_settings_read_as_inactive(tmp_path, monkeypatch):
    managed = tmp_path / "managed.json"
    managed.write_bytes("{}".encode("utf-16"))
    monkeypatch.setattr(claude, "claude_header_mod_root", lambda: None)
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed)
    assert claude.header_mod_active() is False


def test_failed_install_never_enables_a_missing_plugin(tmp_path, monkeypatch):
    managed_path, root, _writes = _managed_env(tmp_path, monkeypatch)
    write = managed_files._sudo_replace

    def refuse_mod_files(target, text, **kwargs):
        if root in target.parents:
            raise PermissionError("denied")
        write(target, text, **kwargs)

    monkeypatch.setattr(managed_files, "_sudo_replace", refuse_mod_files)

    claude.write_tool_config({"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4")

    doc = json.loads(managed_path.read_text())
    assert not {"extraKnownMarketplaces", "enabledPlugins", "prependPlugins"} & set(doc)
    assert not claude.header_mod_active()


def test_revert_removes_the_mod_files_and_folders(tmp_path, monkeypatch):
    _managed_path, root, _writes = _managed_env(tmp_path, monkeypatch)
    claude.write_tool_config({"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4")
    assert (root / "ug-headers/hooks/register.ts").is_file()
    assert (root / f"{claude.CLAUDE_ROUTER_MOD_NAME}/hooks/register.ts").is_file()

    claude.revert_managed_settings()

    assert not root.exists()


def test_revert_keeps_the_guard_when_an_admin_extended_the_list(tmp_path, monkeypatch):
    managed_path, _root, _writes = _managed_env(tmp_path, monkeypatch)
    claude.write_tool_config({"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4")
    doc = json.loads(managed_path.read_text())
    doc["prependPlugins"].append("acme-guard@acme")
    managed_path.write_text(json.dumps(doc), encoding="utf-8")

    claude.revert_managed_settings()

    # A non-empty list without the guard would turn it off, so revert keeps it there.
    assert json.loads(managed_path.read_text())["prependPlugins"] == [
        "sec-default@builtin",
        "acme-guard@acme",
    ]


def test_header_mod_active_needs_every_file(tmp_path, monkeypatch):
    _managed_path, root, _writes = _managed_env(tmp_path, monkeypatch)
    claude.write_tool_config({"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4")
    assert claude.header_mod_active()

    (root / "ug-headers/.claude-plugin/plugin.json").unlink()
    assert not claude.header_mod_active()


def _headless(monkeypatch):
    """No terminal, so writes go through ``sudo -n``: only where sudo needs no password."""
    monkeypatch.setattr(claude, "managed_writes_allowed", _REAL_MANAGED_WRITES_ALLOWED)
    monkeypatch.setattr(managed_files.sys.stdin, "isatty", lambda: False)


def test_headless_configure_installs_and_enables_beside_an_existing_managed_file(
    tmp_path, monkeypatch
):
    # `ug configure --agents claude,codex` from a provisioning script, with passwordless sudo.
    managed_path, root, _writes = _managed_env(tmp_path, monkeypatch, {})
    _headless(monkeypatch)

    claude.write_tool_config({"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4")

    assert (root / "ug-headers/hooks/register.ts").is_file()
    doc = json.loads(managed_path.read_text())
    assert doc["enabledPlugins"] == {
        "ug-headers@ucode-managed": True,
        "ug-smart-router-recipe@ucode-managed": True,
    }
    # Only the mods' entries: a headless run still leaves the rest of ug's settings out.
    assert set(doc) == {
        "extraKnownMarketplaces",
        "enabledPlugins",
        "prependPlugins",
        "appendPlugins",
    }
    assert claude.header_mod_active()


def test_headless_configure_skips_the_mod_without_a_managed_file(tmp_path, monkeypatch):
    # Headless sudo only repairs a managed file in place, so there would be nothing to enable it in.
    managed_path, root, writes = _managed_env(tmp_path, monkeypatch)
    _headless(monkeypatch)

    claude.write_tool_config({"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4")

    assert not root.exists()
    assert not managed_path.exists()
    assert writes == []


def test_headless_configure_without_passwordless_sudo_points_at_a_terminal(
    tmp_path, monkeypatch, capsys
):
    managed_path, root, _writes = _managed_env(tmp_path, monkeypatch, {})
    _headless(monkeypatch)
    write = managed_files._sudo_replace

    def password_required(target, text, **kwargs):
        if root in target.parents:
            raise subprocess.CalledProcessError(1, ["sudo", "-n"], stderr="a password is required")
        write(target, text, **kwargs)

    monkeypatch.setattr(managed_files, "_sudo_replace", password_required)

    claude.write_tool_config({"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4")

    assert "run `ug configure` from a terminal" in " ".join(capsys.readouterr().out.split())
    assert "enabledPlugins" not in json.loads(managed_path.read_text())


@pytest.fixture
def windows(tmp_path, monkeypatch):
    monkeypatch.setenv("ProgramW6432", str(tmp_path / "Program Files"))
    monkeypatch.setattr(managed_files, "current_os", lambda: OS.WINDOWS)
    monkeypatch.setattr(managed_files.system_cross_os, "is_admin", lambda: True)
    monkeypatch.setattr(managed_files, "_windows_replace", _REAL_WINDOWS_REPLACE)
    return tmp_path / "Program Files" / "ClaudeCode" / "ucode-plugins"


def test_windows_installs_and_removes_the_mod_beside_the_managed_file(windows, monkeypatch):
    assert managed_files.claude_header_mod_root() == windows
    files = claude.managed_mod_files(windows)

    managed_files.reconcile_privileged_files(files, display="Claude Code")
    for path, text in files.items():
        assert path.read_text(encoding="utf-8") == text

    managed_files.remove_privileged_tree(windows)
    assert not windows.exists()

    monkeypatch.setenv("UG_SKIP_OS_SETTINGS", "1")
    assert managed_files.claude_header_mod_root() is None


def test_windows_writes_only_the_mod_files_and_needs_an_administrator(windows, monkeypatch):
    with pytest.raises(RuntimeError, match="unexpected managed-settings target"):
        managed_files._windows_replace(windows / "other.json", "{}")
    with pytest.raises(RuntimeError, match="unexpected folder"):
        managed_files.remove_privileged_tree(windows.parent)

    monkeypatch.setattr(managed_files.system_cross_os, "is_admin", lambda: False)
    with pytest.raises(PermissionError):
        managed_files.reconcile_privileged_files(
            claude.managed_mod_files(windows), display="Claude Code"
        )


def test_header_mod_active_accepts_another_installers_copy_without_ug_files(tmp_path, monkeypatch):
    # TODO: remove with the special case once other installers use ug to update managed settings.
    _managed_path, root, _writes = _managed_env(
        tmp_path, monkeypatch, {"enabledPlugins": {"ug-headers@other-managed": True}}
    )
    assert not root.exists()
    assert claude.header_mod_active()
    assert not claude.header_mod_active(require_current=True)


def test_header_mod_active_rejects_retargeted_marketplace_with_current_files(tmp_path, monkeypatch):
    managed_path, root, _writes = _managed_env(tmp_path, monkeypatch, {})
    claude.write_tool_config({"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4")
    for path, text in claude.managed_mod_files(root).items():
        assert path.read_text(encoding="utf-8") == text

    doc = json.loads(managed_path.read_text(encoding="utf-8"))
    doc["extraKnownMarketplaces"]["ucode-managed"]["source"]["path"] = str(tmp_path / "retargeted")
    managed_path.write_text(json.dumps(doc), encoding="utf-8")

    assert claude.header_mod_active()
    assert not claude.header_mod_active(require_current=True)


def test_header_mod_active_rejects_disabled_absent_or_unrelated_plugins(tmp_path, monkeypatch):
    managed_path, _root, _writes = _managed_env(
        tmp_path, monkeypatch, {"enabledPlugins": {"ug-headers@other-managed": False}}
    )
    assert not claude.header_mod_active()

    for doc in (
        {"enabledPlugins": {}},
        {},
        {"enabledPlugins": {"other@other-managed": True}},
        {"enabledPlugins": {"ug-headers@ucode-managed": True}},  # ug's own files are missing
    ):
        managed_path.write_text(json.dumps(doc), encoding="utf-8")
        assert not claude.header_mod_active()
        assert not claude.header_mod_active(require_current=True)


@pytest.mark.parametrize(
    ("installed", "routed", "managed_run"),
    [
        ("missing", True, False),
        ("stale", True, False),
        ("other", True, False),
        ("stale-other", True, False),
        ("recipe-missing", True, False),
        ("current", True, False),
        ("missing", False, False),
        ("missing", True, True),
    ],
)
def test_routed_launch_warns_without_current_managed_mods_and_keeps_launching(
    tmp_path, monkeypatch, installed, routed, managed_run
):
    managed_path, root, writes = _managed_env(tmp_path, monkeypatch, {})
    if installed in {"current", "stale", "stale-other", "recipe-missing"}:
        claude.write_tool_config(
            {"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4"
        )
    if installed in {"stale", "stale-other"}:
        (root / "ug-headers/hooks/register.ts").write_text("// old version\n", encoding="utf-8")
    if installed == "recipe-missing":
        (root / "ug-smart-router-recipe/hooks/register.ts").unlink()
    if installed in {"other", "stale-other"}:
        settings = json.loads(managed_path.read_text())
        settings.setdefault("enabledPlugins", {})["ug-headers@other-managed"] = True
        managed_path.write_text(json.dumps(settings), encoding="utf-8")

    assert claude.header_mod_active() == (
        installed in {"current", "other", "stale-other", "recipe-missing"}
    )
    assert claude.header_mod_active(require_current=True) == (
        installed in {"current", "recipe-missing"}
    )
    assert claude.recipe_mod_active() == (installed in {"current", "stale", "stale-other"})
    monkeypatch.setattr(claude, "_explicit_configure", False)
    monkeypatch.setattr(claude, "published_agent_config_used", lambda: managed_run)
    writes.clear()
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    warning = Mock()
    routed_launch = Mock()
    plain_launch = Mock()
    monkeypatch.setattr(claude, "print_warning", warning)
    monkeypatch.setattr(claude, "ensure_hooks_modules_gate", lambda: None)
    monkeypatch.setattr(claude, "_external_web_search_args", lambda _state, args: args)
    monkeypatch.setattr(claude, "use_server_side_web_search", lambda _state: False)
    monkeypatch.setattr(claude, "_resolve_launch_binary", lambda _binary: "native-claude")
    monkeypatch.setattr(claude.smart_routing_v2, "launch_claude", routed_launch)
    monkeypatch.setattr(claude, "exec_or_spawn", plain_launch)
    monkeypatch.setattr(
        claude,
        "_claude_launch_argv",
        lambda binary, args, **_kwargs: nullcontext(
            claude._ClaudeLaunch([binary, *args], private_settings_file=False)
        ),
    )
    args = ["-p", "Inspect this task"]

    claude.launch({}, args, options=LaunchOptions(launch_smart_routing=routed))

    if routed:
        routed_launch.assert_called_once()
        assert routed_launch.call_args.args == ({}, args)
        assert routed_launch.call_args.kwargs["binary"] == "native-claude"
        plain_launch.assert_not_called()
    else:
        routed_launch.assert_not_called()
        plain_launch.assert_called_once_with(["native-claude", *args])
    if routed and installed != "current":
        if managed_run or installed == "recipe-missing":
            unverifiable = "the request recipe"
        elif installed in {"missing", "other"}:
            unverifiable = "Smart Router language inheritance and the request recipe"
        else:
            unverifiable = "Smart Router language inheritance"
        remedy = (
            "Have an administrator rerun `ug configure --global`."
            if managed_run
            else "Run `ug configure` without `--user` or UG_SKIP_OS_SETTINGS."
        )
        warning.assert_called_once_with(
            f"Cannot verify {unverifiable}: it requires the current UG managed mods. "
            f"{remedy} Routing continues."
        )
        source = Path(__file__).parent / "integration/test_ug_claude_relayed.py"
        assignments = ast.parse(source.read_text(encoding="utf-8")).body
        marker = next(
            ast.literal_eval(node.value)
            for node in assignments
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "MANAGED_MOD_WARNING_MARKER"
                for target in node.targets
            )
        )
        assert marker in warning.call_args.args[0]
    else:
        warning.assert_not_called()
    assert writes == []
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("managed_run", [False, True], ids=["merge", "managed-run"])
def test_launch_warns_when_ug_headers_cannot_reach_claude(monkeypatch, managed_run):
    warnings: list[str] = []
    monkeypatch.setenv("UG_HEADERS", "X-Team: eng")
    monkeypatch.setattr(claude, "header_mod_active", lambda: False)
    monkeypatch.setattr(claude, "_managed_env_sets_custom_headers", lambda: True)
    monkeypatch.setattr(claude, "published_agent_config_used", lambda: managed_run)
    monkeypatch.setattr(claude, "print_warning", warnings.append)
    claude._warn_if_launch_headers_dropped()
    assert len(warnings) == 1
    if managed_run:
        assert "published agent configuration" in warnings[0]
        assert "`http_headers`" in warnings[0]
        assert "Run `ug configure`" not in warnings[0]
    else:
        assert "Run `ug configure`" in warnings[0]


def test_launch_without_ug_headers_or_with_an_active_mod_says_nothing(monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(claude, "print_warning", warnings.append)
    monkeypatch.setattr(claude, "published_agent_config_used", lambda: True)
    monkeypatch.delenv("UG_HEADERS", raising=False)
    claude._warn_if_launch_headers_dropped()
    monkeypatch.setenv("UG_HEADERS", "X-Team: eng")
    monkeypatch.setattr(claude, "_managed_env_sets_custom_headers", lambda: True)
    monkeypatch.setattr(claude, "header_mod_active", lambda: True)
    claude._warn_if_launch_headers_dropped()
    # Without managed headers or a managed run, the launch's --settings delivers them.
    monkeypatch.setattr(claude, "_managed_env_sets_custom_headers", lambda: False)
    monkeypatch.setattr(claude, "published_agent_config_used", lambda: False)
    monkeypatch.setattr(claude, "header_mod_active", lambda: False)
    claude._warn_if_launch_headers_dropped()
    assert warnings == []


@pytest.mark.parametrize("managed_run", [False, True])
def test_launch_lists_reserved_headers_for_the_mod_and_names_the_dropped_ones(
    monkeypatch, managed_run
):
    warnings: list[str] = []
    monkeypatch.setattr(claude, "print_warning", warnings.append)
    monkeypatch.setattr(claude, "published_agent_config_used", lambda: managed_run)
    monkeypatch.setenv(
        "UG_HEADERS", "authorization: Bearer secret-value\nX-Team: eng\ncontent-type: text/plain"
    )
    claude._reserve_launch_headers()
    reserved = claude.os.environ[claude.CLAUDE_RESERVED_HEADERS_ENV_VAR].split(",")
    assert {"authorization", "x-api-key", "content-type"} <= set(reserved)
    assert "x-team" not in reserved
    if managed_run:
        # The managed run's own warning already says no launch header is sent.
        assert warnings == []
    else:
        assert len(warnings) == 1
        assert "authorization, content-type" in warnings[0]
        assert "X-Team" not in warnings[0] and "secret-value" not in warnings[0]


def test_launch_without_reserved_headers_drops_nothing_and_says_nothing(monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(claude, "print_warning", warnings.append)
    monkeypatch.setattr(claude, "published_agent_config_used", lambda: False)
    monkeypatch.setenv("UG_HEADERS", "X-Team: eng")
    claude._reserve_launch_headers()
    monkeypatch.delenv("UG_HEADERS")
    claude._reserve_launch_headers()
    assert warnings == []
    assert claude.os.environ[claude.CLAUDE_RESERVED_HEADERS_ENV_VAR]


@pytest.mark.parametrize(
    ("flag", "workspace", "relayed", "version", "current_mod", "expected"),
    [
        (None, WS, False, "2.1.325", True, "active"),
        ("", WS, False, "2.1.325", True, "active"),
        ("0", WS, False, "2.1.325", True, "off"),
        ("1", None, False, "2.1.325", True, "off"),
        (None, WS, True, "2.1.325", True, "off"),
        (None, WS, False, "2.1.290", True, "version"),
        (None, WS, False, "2.1.320", True, "version"),
        (None, WS, False, "unknown", True, "unknown_version"),
        (None, WS, False, "2.1.325", False, "mod"),
        ("1", WS, False, "2.1.321", True, "active"),
        ("1", WS, False, "2.1.325", True, "active"),
    ],
)
def test_cache_boundary_launch_guard(
    monkeypatch, flag, workspace, relayed, version, current_mod, expected
):
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", raising=False)
    monkeypatch.setenv("UG_CLAUDE_GPT_CACHE_BOUNDARY_BASE_URL", "https://inherited.invalid")
    if flag is None:
        monkeypatch.delenv("UG_CLAUDE_GPT_CACHE_BOUNDARY", raising=False)
    else:
        monkeypatch.setenv("UG_CLAUDE_GPT_CACHE_BOUNDARY", flag)
    version_check = Mock(return_value=version)
    mod_check = Mock(return_value=current_mod)
    warnings = []
    diagnostics = []
    monkeypatch.setattr(claude, "agent_version", version_check)
    monkeypatch.setattr(claude, "header_mod_active", mod_check)
    monkeypatch.setattr(claude, "print_warning", warnings.append)
    monkeypatch.setattr(claude, "_debug", lambda _label, detail: diagnostics.append(detail))

    claude._configure_gpt_cache_boundary({"workspace": workspace, "claude_relayed": relayed})

    assert claude.os.environ.get("UG_CLAUDE_GPT_CACHE_BOUNDARY_BASE_URL") == (
        f"{WS}/ai-gateway/anthropic" if expected == "active" else ""
    )
    assert warnings == []
    if expected in {"version", "unknown_version"}:
        reason = "2.1.321" if expected == "version" else "could not determine Claude Code version"
        assert len(diagnostics) == 1 and reason in diagnostics[0]
        mod_check.assert_not_called()
    elif expected == "mod":
        assert len(diagnostics) == 1 and "current UG managed mod" in diagnostics[0]
        mod_check.assert_called_once_with(require_current=True)
    else:
        assert diagnostics == []
    if expected == "off":
        version_check.assert_not_called()
        mod_check.assert_not_called()


@pytest.mark.parametrize("routing", [False, True])
def test_launch_keeps_cache_base_for_plain_launch_and_routing_fallback(
    tmp_path, monkeypatch, routing
):
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", raising=False)
    _managed_path, _root, writes = _managed_env(tmp_path, monkeypatch, {})
    state = {"workspace": WS, "codex_models": []}
    claude.write_tool_config(state, "databricks-claude-sonnet-4")
    assert claude.header_mod_active(require_current=True)
    writes.clear()
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}

    monkeypatch.setattr(claude, "_explicit_configure", False)
    monkeypatch.delenv("UG_CLAUDE_GPT_CACHE_BOUNDARY", raising=False)
    monkeypatch.setenv("UG_CLAUDE_GPT_CACHE_BOUNDARY_BASE_URL", "https://inherited.invalid")
    monkeypatch.setattr(claude, "agent_version", lambda _binary: "2.1.325")
    monkeypatch.setattr(claude, "ensure_hooks_modules_gate", lambda: None)
    monkeypatch.setattr(claude, "_external_web_search_args", lambda _state, args: args)
    monkeypatch.setattr(claude, "use_server_side_web_search", lambda _state: False)
    monkeypatch.setattr(claude, "_resolve_launch_binary", lambda _binary: "native-claude")
    monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "token")
    routed = Mock(side_effect=claude.smart_routing_v2.ClaudeRoutingSetupError("setup failed"))
    spawn_base_urls = []

    def observe_plain_spawn(_argv):
        spawn_base_urls.append(claude.os.environ.get("UG_CLAUDE_GPT_CACHE_BOUNDARY_BASE_URL"))

    plain = Mock(side_effect=observe_plain_spawn)
    monkeypatch.setattr(claude.smart_routing_v2, "launch_claude", routed)
    monkeypatch.setattr(claude, "exec_or_spawn", plain)
    monkeypatch.setattr(
        claude,
        "_claude_launch_argv",
        lambda binary, args, **_kwargs: nullcontext(
            claude._ClaudeLaunch([binary, *args], private_settings_file=False)
        ),
    )

    claude.launch(
        state, ["-p", "Inspect this task"], options=LaunchOptions(launch_smart_routing=routing)
    )

    if routing:
        routed.assert_called_once()
    else:
        routed.assert_not_called()
    plain.assert_called_once_with(["native-claude", "-p", "Inspect this task"])
    assert spawn_base_urls == [f"{WS}/ai-gateway/anthropic"]
    assert (
        claude.os.environ["UG_CLAUDE_GPT_CACHE_BOUNDARY_BASE_URL"] == f"{WS}/ai-gateway/anthropic"
    )
    assert writes == []
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("skip_mode", ["published", "env"])
def test_managed_mod_checks_still_find_installed_mods_when_writes_are_skipped(
    tmp_path, monkeypatch, skip_mode
):
    managed_path = tmp_path / "managed-settings.json"
    root = tmp_path / "ucode-plugins"
    for path, content in claude.managed_mod_files(root).items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    settings = claude.enable_managed_mods(
        {}, root, (claude.CLAUDE_HEADER_MOD_ID, claude.CLAUDE_ROUTER_MOD_ID)
    )
    managed_path.write_text(json.dumps(settings), encoding="utf-8")
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed_path)
    monkeypatch.setattr(claude, "claude_header_mod_root", managed_files.claude_header_mod_root)
    monkeypatch.setattr(claude, "claude_header_mod_install_root", lambda: root)
    monkeypatch.setattr(managed_files, "claude_header_mod_install_root", lambda: root)
    if skip_mode == "published":
        monkeypatch.setattr(
            managed_files, "published_agent_config_marker", lambda: {"workspace": WS, "agents": {}}
        )
    else:
        monkeypatch.setenv("UG_SKIP_OS_SETTINGS", "1")

    assert managed_files.claude_header_mod_root() is None
    assert claude.recipe_mod_active() is True
    assert claude.header_mod_active(require_current=True) is True


@pytest.mark.parametrize("stale", [False, True], ids=["current-recipe", "stale-recipe"])
def test_published_agent_config_routed_launch_checks_recipe_mod_only(tmp_path, monkeypatch, stale):
    managed_path = tmp_path / "managed-settings.json"
    root = tmp_path / "ucode-plugins"
    for path, content in claude.managed_mod_files(root).items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    if stale:
        (root / f"{claude.CLAUDE_ROUTER_MOD_NAME}/hooks/register.ts").write_text(
            "// stale\n", encoding="utf-8"
        )
    # Managed runs intentionally enable only the recipe mod, never the header mod.
    settings = claude.enable_managed_mods({}, root, (claude.CLAUDE_ROUTER_MOD_ID,))
    managed_path.write_text(json.dumps(settings), encoding="utf-8")

    monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed_path)
    monkeypatch.setattr(claude, "claude_header_mod_root", managed_files.claude_header_mod_root)
    monkeypatch.setattr(claude, "claude_header_mod_install_root", lambda: root)
    monkeypatch.setattr(managed_files, "claude_header_mod_install_root", lambda: root)
    monkeypatch.setattr(
        managed_files, "published_agent_config_marker", lambda: {"workspace": WS, "agents": {}}
    )
    warning = Mock()
    routed_launch = Mock()
    monkeypatch.setattr(claude, "print_warning", warning)
    monkeypatch.setattr(claude, "ensure_hooks_modules_gate", lambda: None)
    monkeypatch.setattr(claude, "_external_web_search_args", lambda _state, args: args)
    monkeypatch.setattr(claude, "use_server_side_web_search", lambda _state: False)
    monkeypatch.setattr(claude, "_resolve_launch_binary", lambda _binary: "native-claude")
    monkeypatch.setattr(claude.smart_routing_v2, "launch_claude", routed_launch)

    claude.launch({}, ["-p", "Inspect this task"], options=LaunchOptions(launch_smart_routing=True))

    routed_launch.assert_called_once()
    if stale:
        warning.assert_called_once()
        message = warning.call_args.args[0]
        assert "the request recipe" in message
        assert "language inheritance" not in message
        assert "ug configure --global" in message
    else:
        warning.assert_not_called()


@pytest.mark.parametrize("policy", ["1", "0"])
def test_cache_boundary_preserves_nonessential_traffic_policy(monkeypatch, policy):
    monkeypatch.setenv("UG_CLAUDE_GPT_CACHE_BOUNDARY", "1")
    monkeypatch.setenv("UG_CLAUDE_GPT_CACHE_BOUNDARY_BASE_URL", "https://inherited.invalid")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", policy)
    version = Mock()
    warnings = []
    diagnostics = []
    monkeypatch.setattr(claude, "agent_version", version)
    monkeypatch.setattr(claude, "print_warning", warnings.append)
    monkeypatch.setattr(claude, "_debug", lambda _label, detail: diagnostics.append(detail))

    claude._configure_gpt_cache_boundary({"workspace": WS})

    assert claude.os.environ["UG_CLAUDE_GPT_CACHE_BOUNDARY_BASE_URL"] == ""
    assert claude.os.environ["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == policy
    assert warnings == []
    assert len(diagnostics) == 1 and "nonessential-traffic policy" in diagnostics[0]
    version.assert_not_called()


def test_the_mods_built_in_reservations_are_the_headers_ug_reserves():
    # A claude started without ug gets no reserved list, so the mod's own must match ug's.
    source = (Path(claude.__file__).with_name("claude_header_mod") / "register.ts").read_text(
        encoding="utf-8"
    )
    built_in = re.search(r"ALWAYS_RESERVED_HEADERS[^=]*=\s*\[(.*?)\];", source, re.DOTALL)
    assert built_in is not None
    assert sorted(re.findall(r"'([^']+)'", built_in.group(1))) == sorted(
        claude._LAUNCH_RESERVED_HEADERS
    )
