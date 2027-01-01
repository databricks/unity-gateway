"""Executable-selection evidence never exports process arguments or user files."""

import json
import os

import pytest

from tests.integration.utils.codex_handoff import (
    bundled_executable_selection,
    process_handoff_metadata,
)
from tests.integration.utils.macos_app import (
    codex_adapter_diagnostics,
    codex_adapter_file_diagnostics,
)


def test_pinned_bundle_selection_reads_plaintext_references_without_executing(tmp_path):
    bundle = tmp_path / "ChatGPT.app"
    resources = bundle / "Contents/Resources"
    resources.mkdir(parents=True)
    (resources / "app.asar").write_bytes(b"public code:process.env.CODEX_CLI_PATH||fallback;")

    evidence = bundled_executable_selection(bundle)

    assert evidence["sources"][0]["path"] == "app.asar"
    assert evidence["sources"][0]["references"][0]["variable"] == "CODEX_CLI_PATH"
    assert "process.env.CODEX_CLI_PATH" in evidence["sources"][0]["references"][0]["context"]


def test_runtime_override_context_includes_selection_helper_with_fixed_limit(tmp_path):
    bundle = tmp_path / "ChatGPT.app"
    resources = bundle / "Contents/Resources"
    resources.mkdir(parents=True)
    name = "CODEX_APP_RUNTIME_CLI_PATH"
    data = name + " " * 8192 + "publicRuntimeSelection()" + " " * 32768 + "outsideContext()"
    (resources / "app.asar").write_text(data)

    reference = bundled_executable_selection(bundle)["sources"][0]["references"][0]

    assert reference["variable"] == name
    assert "publicRuntimeSelection()" in reference["context"]
    assert "outsideContext()" not in reference["context"]
    assert len(reference["context"]) == len(name) + 32768


def test_process_handoff_excludes_values_and_unrelated_processes(tmp_path):
    bundle = tmp_path / "ChatGPT.app"
    native = bundle / "Contents/Resources/codex"
    listing = f"100 1 {bundle}/Contents/MacOS/ChatGPT\n101 100 {native}\n102 100 /private/python3.12\n999 1 /private/other\n"
    commands = {
        101: f"{native} -c api_key=private-token app-server --listen stdio://",
        102: "/private/python3.12 /private/ug-codex-desktop app-server",
        999: "/private/other private-unrelated",
    }

    evidence = process_handoff_metadata(100, listing, commands, bundle)
    encoded = json.dumps(evidence)

    assert {row["pid"] for row in evidence["processes"]} == {100, 101, 102}
    native_row = next(row for row in evidence["processes"] if row["pid"] == 101)
    assert native_row["kind"] == "native_cli" and native_row["known_config_flag"] is True
    assert native_row["app_server_position_with_executable"] == 3
    assert (
        next(row for row in evidence["processes"] if row["pid"] == 102)["adapter_argument_present"]
        is True
    )
    assert all(
        value not in encoded
        for value in ("private-token", "api_key", "/private", "private-unrelated")
    )


def test_process_handoff_reports_parse_failure_without_exporting_input(tmp_path):
    evidence = process_handoff_metadata(
        100, "100 1 /private/python", {100: 'python "private-unclosed'}, tmp_path / "app"
    )

    assert evidence["processes"][0]["arguments_parsed"] is False
    assert "private-unclosed" not in json.dumps(evidence)


@pytest.mark.parametrize("link", [False, True] if os.name != "nt" else [False])
def test_bundle_selection_never_reads_user_files_outside_resources(tmp_path, link):
    bundle = tmp_path / "ChatGPT.app"
    resources = bundle / "Contents/Resources"
    resources.mkdir(parents=True)
    outside = tmp_path / "private.txt"
    outside.write_text("CODEX_CLI_PATH private-user-data")
    if link:
        (resources / "app.asar").symlink_to(outside)

    evidence = bundled_executable_selection(bundle)

    assert evidence["sources"] == []
    assert "private-user-data" not in json.dumps(evidence)


def test_adapter_file_capture_exports_only_validated_metadata(tmp_path):
    directory = tmp_path / ".ucode/codex-desktop"
    directory.mkdir(parents=True)
    entry = {"event": "entry", "sequence": 1, "argument_count": 6}
    lines = [
        "private-unrelated-text",
        "UG_CODEX_DESKTOP_ADAPTER " + json.dumps(entry),
        'UG_CODEX_DESKTOP_ADAPTER {"event":"entry","sequence":2,"secret":"private-value"}',
    ]
    (directory / "adapter-123.log").write_text("\n".join(lines))
    (directory / "credentials.json").write_text("private-credentials")
    (directory / "adapter-user.log").write_text("private-user")

    report = codex_adapter_file_diagnostics(tmp_path)

    assert len(report["processes"]) == 1
    assert report["processes"][0]["pid"] == 123
    assert report["processes"][0]["records"] == [entry]
    assert report["processes"][0]["invalid_count"] == 1
    assert "private-" not in json.dumps(report)


def test_adapter_file_capture_bounds_processes_and_file_size(tmp_path):
    directory = tmp_path / ".ucode/codex-desktop"
    directory.mkdir(parents=True)
    for pid in range(17):
        (directory / f"adapter-{pid}.log").write_text("x" * (64 * 2048 + 1))

    report = codex_adapter_file_diagnostics(tmp_path)

    assert report["truncated"] is True
    assert len(report["processes"]) == 16
    assert all(row["file_truncated"] for row in report["processes"])
    assert all(row["records"] == [] for row in report["processes"])


@pytest.mark.parametrize("link", [False, True] if os.name != "nt" else [False])
def test_adapter_file_capture_does_not_follow_external_files(tmp_path, link):
    home = tmp_path / "home"
    directory = home / ".ucode/codex-desktop"
    directory.mkdir(parents=True)
    outside = tmp_path / "private.log"
    outside.write_text('UG_CODEX_DESKTOP_ADAPTER {"event":"entry","sequence":1}')
    if link:
        (directory / "adapter-123.log").symlink_to(outside)

    report = codex_adapter_file_diagnostics(home)

    assert report["processes"] == []


@pytest.mark.parametrize(
    "reason,setting",
    [
        ("cwd_missing", "other"),
        ("workspace_changed", "other"),
        ("settings_changed", "features"),
        ("settings_changed", "model_provider"),
        ("settings_changed", "responses_api_metadata"),
    ],
)
def test_preflight_metadata_preserves_only_fixed_reasons_and_setting_labels(reason, setting):
    record = {
        "event": "error",
        "sequence": 6,
        "error_kind": "value",
        "error_reason": reason,
        "setting": setting,
        "ownership": "unknown",
    }
    report = codex_adapter_diagnostics("UG_CODEX_DESKTOP_ADAPTER " + json.dumps(record))

    assert report["records"] == [record]


@pytest.mark.parametrize("field", ["error_reason", "setting"])
def test_preflight_metadata_drops_arbitrary_labels(field):
    record = {"event": "error", "sequence": 6, field: "private-setting-or-exception-text"}

    report = codex_adapter_diagnostics("UG_CODEX_DESKTOP_ADAPTER " + json.dumps(record))

    assert report["records"] == []
    assert report["invalid_count"] == 1
    assert "private-setting-or-exception-text" not in json.dumps(report)


@pytest.mark.parametrize("reason", ["accepted", "stale_user_config", "missing_auth", "invalid_cli"])
def test_spawn_hook_metadata_preserves_fixed_stage_without_private_values(reason):
    record = {
        "event": "spawn_hook",
        "sequence": 3,
        "stage": "preflight",
        "hook_reason": reason,
        "success": False,
    }

    report = codex_adapter_diagnostics("UG_CODEX_DESKTOP_ADAPTER " + json.dumps(record))

    assert report["records"] == [record]


@pytest.mark.parametrize("field", ["stage", "hook_reason"])
def test_spawn_hook_metadata_rejects_arbitrary_stage_or_reason(field):
    record = {"event": "spawn_hook", "sequence": 3, field: "private-stage-or-exception"}

    report = codex_adapter_diagnostics("UG_CODEX_DESKTOP_ADAPTER " + json.dumps(record))

    assert report["records"] == []
    assert report["invalid_count"] == 1
    assert "private-stage-or-exception" not in json.dumps(report)


@pytest.mark.parametrize(
    "reason",
    [
        "root_path",
        "path_type",
        "path_permissions",
        "thread_id",
        "parent_size",
        "parent_json",
        "parent_schema",
        "parent_chain",
        "parent_changed",
        "controls_missing",
        "controls_environment",
        "proof_size",
        "proof_json",
        "proof_record_schema",
        "proof_schema",
        "cwd_missing",
        "cwd_changed",
        "project_override",
        "configuration",
        "digest_mismatch",
        "other",
    ],
)
def test_binding_metadata_preserves_fixed_guard_reason(reason):
    record = {
        "event": "spawn_hook",
        "sequence": 3,
        "stage": "error",
        "hook_reason": "invalid_binding",
        "binding_reason": reason,
        "error_kind": "value",
        "success": False,
    }

    report = codex_adapter_diagnostics("UG_CODEX_DESKTOP_ADAPTER " + json.dumps(record))

    assert report["records"] == [record]


@pytest.mark.parametrize("target", ["root", "thread", "parent", "controls", "proof"])
def test_binding_file_capture_preserves_fixed_target(tmp_path, target):
    directory = tmp_path / ".ucode/codex-desktop"
    directory.mkdir(parents=True)
    record = {
        "event": "spawn_hook",
        "sequence": 3,
        "stage": "error",
        "hook_reason": "invalid_binding",
        "binding_reason": "path_permissions",
        "binding_target": target,
        "error_kind": "value",
        "success": False,
    }
    (directory / "adapter-123.log").write_text("UG_CODEX_DESKTOP_ADAPTER " + json.dumps(record))

    report = codex_adapter_file_diagnostics(tmp_path)

    assert report["processes"][0]["records"] == [record]


@pytest.mark.parametrize("field", ["binding_reason", "binding_target"])
@pytest.mark.parametrize("value", ["private-value", None, 3, True, [], {"secret": "value"}])
def test_binding_metadata_rejects_private_or_mistyped_fields(field, value):
    record = {
        "event": "spawn_hook",
        "sequence": 3,
        "stage": "error",
        "hook_reason": "invalid_binding",
        field: value,
    }

    report = codex_adapter_diagnostics("UG_CODEX_DESKTOP_ADAPTER " + json.dumps(record))

    assert report["records"] == []
    assert report["invalid_count"] == 1
    assert "private-value" not in json.dumps(report)


@pytest.mark.parametrize("state", ["complete", "pending", "lost", "limited", "missing", "invalid"])
def test_native_settings_baseline_requires_latest_complete_activity(tmp_path, state):
    from types import SimpleNamespace

    from tests.integration.utils.codex_commands import wait_for_native_settings

    directory = tmp_path / ".ucode/codex-desktop"
    directory.mkdir(parents=True)
    records = [
        {
            "event": "settings_activity",
            "sequence": 1,
            "stage": "entry",
            "method": "initialize",
            "pending_count": 0,
            "tracking_complete": True,
        },
        {
            "event": "settings_activity",
            "sequence": 2,
            "stage": "entry",
            "method": "plugin/install",
            "pending_count": 1,
            "tracking_complete": True,
        },
    ]
    if state != "pending":
        records.append(
            {
                "event": "settings_activity",
                "sequence": 3,
                "stage": "return",
                "method": "plugin/install",
                "pending_count": -1 if state == "invalid" else 0,
                "tracking_complete": state != "lost",
                "success": True,
            }
        )
    if state == "limited":
        records.append({"event": "limit", "sequence": 64})
    if state == "missing":
        records = []
    (directory / "adapter-123.log").write_text(
        "".join("UG_CODEX_DESKTOP_ADAPTER " + json.dumps(row) + "\n" for row in records)
    )
    captured = {}
    session = SimpleNamespace(
        home=tmp_path, record=lambda name, value: captured.update({name: value})
    )
    if state == "complete":
        wait_for_native_settings(session, {123}, timeout=0)
        assert captured["desktop-settings-startup.json"]["ready"] is True
        assert captured["desktop-settings-startup.json"]["processes"][0]["sequence"] == 3
    else:
        with pytest.raises(AssertionError):
            wait_for_native_settings(session, {123}, timeout=0)
        assert captured["desktop-settings-startup.json"]["ready"] is False
