"""Configure-only orchestration with real temporary Desktop profile files."""

import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from tests.integration.utils.model_discovery import claude_desktop_model_id as desktop_alias
from tests.owners import TestOwner
from ucode import cli
from ucode import state as state_store
from ucode.agents.desktop import claude as claude_desktop
from ucode.agents.desktop import claude_config as desktop_config
from ucode.agents.desktop import setup as desktop_setup
from ucode.constants import (
    MODEL_PROVIDER_SERVICE_HEADER,
    MODEL_SERVICE_PARENT_SCHEMA_HEADER,
)
from ucode.databricks import AnthropicModelCatalog
from ucode.mcp import McpRevertResult


@pytest.fixture(params=["darwin", "win32", "linux"])
def desktop(request, monkeypatch, tmp_path):
    home = tmp_path / "home"
    local_app_data = tmp_path / "relocated local app data"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    roots = {
        "darwin": home / "Library" / "Application Support" / "Claude-3p",
        "win32": local_app_data / "Claude-3p",
        "linux": home / ".config" / "Claude-3p",
    }
    directory = roots[request.param] / "configLibrary"
    directory.mkdir(parents=True)
    (directory / "_meta.json").write_text(json.dumps({"entries": []}))
    monkeypatch.setattr(
        desktop_setup,
        "sys",
        SimpleNamespace(
            platform=request.param, executable=str(tmp_path / "venv with spaces" / "python")
        ),
    )
    monkeypatch.setattr(claude_desktop, "sys", SimpleNamespace(platform=request.param))
    monkeypatch.setattr(claude_desktop, "APP_DIR", tmp_path / "ug")
    monkeypatch.setattr(
        desktop_setup, "get_databricks_token", lambda host, profile: "component-token"
    )
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: AnthropicModelCatalog(
            model_ids=[
                "system.ai.claude-haiku-4-5",
                "system.ai.oss-model",
                "anthropic-aigw-2b40afe0-system.ai.gpt-5-6-luna",
                "anthropic-aigw-12e8d1ee-system.ai.gpt-5-6-sol",
            ],
            model_id_to_display_name={},
        ),
    )
    return directory


def configured_profile(directory):
    metadata = json.loads((directory / "_meta.json").read_text())
    return json.loads((directory / f"{metadata['appliedId']}.json").read_text())


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("source", ["static", "discovery", "schema", "provider"])
def test_desktop_migrates_only_hosted_non_claude_models(desktop, monkeypatch, source):
    models = [
        "system.ai.gpt-5",
        "main.models.custom",
        "gpt_catalog.models.gpt-5",
        "gpt-5[1m]",
        "main.models.custom[1m]",
        "system.ai.claude-sonnet-5[1m]",
    ]
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *a, **kw: AnthropicModelCatalog(models, {}),
    )
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    if source == "static":
        state["claude_static_models"] = models
    elif source == "schema":
        state["model_locations"] = {"claude": "main.models"}
    elif source == "provider":
        state["provider_services"] = {"claude": "main.models.provider"}

    expected = [
        "system.ai.gpt-5"
        if source == "provider"
        else "anthropic-aigw-115121115116101109.097105.103112116045053[1m]",
        *models[1:],
    ]
    for _ in range(2):
        desktop_setup.configure_claude_desktop(state)
        profile = configured_profile(desktop)
        inventory = profile["inferenceModels"]
        assert profile["modelDiscoveryEnabled"] is False
        if source == "schema":
            assert (
                profile["inferenceCustomHeaders"][MODEL_SERVICE_PARENT_SCHEMA_HEADER]
                == "main.models"
            )
        elif source == "provider":
            assert (
                profile["inferenceCustomHeaders"][MODEL_PROVIDER_SERVICE_HEADER]
                == "main.models.provider"
            )
        assert [model["name"] for model in inventory] == expected
        assert all("prefer1m" not in model for model in inventory[1:])
    assert models[0] == "system.ai.gpt-5"


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("alias_source", ["workspace", "schema", "unavailable"])
def test_static_custom_aliases_survive_reconfigure(desktop, monkeypatch, alias_source):
    custom = "main.models.custom"
    alias = "anthropic-aigw-42886d28-main.models.custom"
    claude = "system.ai.claude-sonnet-5[1m]"
    models = [custom, "system.ai.gpt-5", custom, claude]

    def catalog(workspace, token, *, provider=None, parent_schema=None):
        advertised = (alias_source == "workspace" and parent_schema is None) or (
            alias_source == "schema" and parent_schema == "main.models"
        )
        return AnthropicModelCatalog([alias, "main.models.not_selected"] if advertised else [], {})

    monkeypatch.setattr(desktop_setup, "list_anthropic_model_catalog", catalog)
    state = {
        "workspace": "https://workspace.example",
        "profile": "chosen-profile",
        "claude_static_models": models,
    }
    expected_custom = (
        custom
        if alias_source == "unavailable"
        else "anthropic-aigw-109097105110.109111100101108115.099117115116111109"
    )
    expected = [
        {"name": expected_custom, "labelOverride": custom},
        {
            "name": "anthropic-aigw-115121115116101109.097105.103112116045053[1m]",
            "labelOverride": "GPT 5",
            "prefer1m": True,
        },
        {"name": expected_custom, "labelOverride": custom},
        {"name": claude, "labelOverride": "Claude Sonnet 5", "behavesAs": "claude-sonnet-5"},
    ]
    for _ in range(2):
        desktop_setup.configure_claude_desktop(state)
        assert configured_profile(desktop)["inferenceModels"] == expected
    assert state["claude_static_models"] == models


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("source", ["static", "schema"])
def test_custom_service_names_are_encoded_only_for_desktop(desktop, monkeypatch, source):
    models = [
        "main.mcao.my_model_service",
        "main.mcao.my_gpt_model_service",
        "main.mcao.claude_gpt",
        "main.mcao.my_gpt[1m]",
    ]
    expected = [
        "anthropic-aigw-109097105110.109099097111.109121095109111100101108095115101114118105099101",
        "anthropic-aigw-109097105110.109099097111.109121095103112116095109111100101108095115101114118105099101",
        "anthropic-aigw-109097105110.109099097111.099108097117100101095103112116",
        "anthropic-aigw-109097105110.109099097111.109121095103112116091049109093",
    ]
    advertised = "anthropic-aigw-42886d28-main.models.custom"
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: AnthropicModelCatalog([*models, advertised], {}),
    )
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    if source == "static":
        state["claude_static_models"] = models.copy()
    else:
        state["model_locations"] = {"claude": "main.mcao"}
        expected.append("anthropic-aigw-109097105110.109111100101108115.099117115116111109")
    for _ in range(2):
        desktop_setup.configure_claude_desktop(state)
        profile = configured_profile(desktop)
        labels = models if source == "static" else [*models, "main.models.custom"]
        assert profile["inferenceModels"] == [
            {"name": wire, "labelOverride": label}
            for wire, label in zip(expected, labels, strict=True)
        ]
        assert profile["modelDiscoveryEnabled"] is False
    if source == "static":
        assert state["claude_static_models"] == models


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("source", ["static", "schema"])
@pytest.mark.parametrize("support", ["raw", "failed", "advertised", "schema_advertised"])
@pytest.mark.parametrize(
    ("model", "numeric"),
    [
        (
            "main.mcao.my_gpt_model_service",
            "anthropic-aigw-109097105110.109099097111.109121095103112116095109111100101108095115101114118105099101",
        ),
        (
            "main.mcao.claude_gpt",
            "anthropic-aigw-109097105110.109099097111.099108097117100101095103112116",
        ),
    ],
    ids=["gpt-name", "claude-gpt-name"],
)
def test_custom_desktop_encoding_requires_workspace_alias_support(
    desktop, monkeypatch, source, support, model, numeric
):
    def catalog(*args, parent_schema=None, **kwargs):
        if parent_schema:
            if support == "schema_advertised":
                return AnthropicModelCatalog([model, "anthropic-aigw-12345678-main.mcao.other"], {})
            return AnthropicModelCatalog([model], {})
        if support == "advertised":
            return AnthropicModelCatalog(["anthropic-aigw-73ea02b2-system.ai.glm-5-2"], {})
        if support == "failed":
            return AnthropicModelCatalog([], {}, error_msg="Discovery unavailable")
        return AnthropicModelCatalog([model], {})

    monkeypatch.setattr(desktop_setup, "list_anthropic_model_catalog", catalog)
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    if source == "static":
        state["claude_static_models"] = [model]
    else:
        state["model_locations"] = {"claude": "main.mcao"}
    expected = [
        {
            "name": numeric if support in {"advertised", "schema_advertised"} else model,
            "labelOverride": model,
        }
    ]
    if source == "schema" and support == "schema_advertised":
        expected.append(
            {
                "name": "anthropic-aigw-109097105110.109099097111.111116104101114",
                "labelOverride": "main.mcao.other",
            }
        )
    for _ in range(2):
        desktop_setup.configure_claude_desktop(state)
        assert configured_profile(desktop)["inferenceModels"] == expected


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("duplicate_labels", [False, True])
def test_provider_model_metadata_is_preserved(desktop, monkeypatch, duplicate_labels):
    models = [
        "system.ai.gpt-5[1m]",
        "anthropic-aigw-3a82a4ec-system.ai.gpt-5[1m]",
        "anthropic-aigw-115121115116101109.097105.103112116045053[1m]",
        "system.ai.claude-sonnet-5[1m]",
    ]
    labels = (
        ["Same label"] * 4
        if duplicate_labels
        else ["GPT raw", "GPT alias", "GPT numeric", "Claude"]
    )
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *a, **kw: AnthropicModelCatalog(models, dict(zip(models, labels, strict=True))),
    )
    state = {
        "workspace": "https://workspace.example",
        "profile": "chosen-profile",
        "provider_services": {"claude": "main.models.provider"},
    }

    desktop_setup.configure_claude_desktop(state)

    assert configured_profile(desktop)["inferenceModels"] == [
        {
            "name": model,
            "labelOverride": model if duplicate_labels else label,
            **({"behavesAs": "claude-sonnet-5"} if model == models[-1] else {}),
        }
        for model, label in zip(models, labels, strict=True)
    ]


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("wire_format", ["legacy", "numeric"])
def test_encoded_catalog_ids_are_not_used_as_display_labels(desktop, monkeypatch, wire_format):
    entity = "system.ai.gpt-5"
    wire_id = (
        "anthropic-aigw-3a82a4ec-system.ai.gpt-5"
        if wire_format == "legacy"
        else desktop_alias(entity)
    )
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: AnthropicModelCatalog([wire_id], {wire_id: wire_id}),
    )

    desktop_setup.configure_claude_desktop(
        {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    )

    assert configured_profile(desktop)["inferenceModels"] == [
        {"name": desktop_alias(entity), "labelOverride": "GPT 5", "prefer1m": True}
    ]


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_static_hosted_models_keep_catalog_alias_labels(desktop, monkeypatch):
    model = "system.ai.gpt-5"
    alias = "anthropic-aigw-3a82a4ec-system.ai.gpt-5"
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *a, **kw: AnthropicModelCatalog([alias], {alias: "Hosted GPT label"}),
    )

    desktop_setup.configure_claude_desktop(
        {
            "workspace": "https://workspace.example",
            "profile": "chosen-profile",
            "claude_static_models": [model],
        }
    )

    assert configured_profile(desktop)["inferenceModels"] == [
        {"name": desktop_alias(model), "labelOverride": "Hosted GPT label", "prefer1m": True}
    ]


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("source", ["static", "discovery"])
def test_desktop_keeps_claude_metadata_names_and_gpt_context_hints(desktop, monkeypatch, source):
    models = [
        "system.ai.claude-sonnet-5[1m]",
        "system.ai.gpt-5",
        "system.ai.gpt-oss-120b",
        "system.ai.claude-haiku-4-5",
        "system.ai.gpt-5[200k]",
        "main.models.custom[1m]",
    ]
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: AnthropicModelCatalog(
            models, {"system.ai.gpt-5": "GPT configured label"}
        ),
    )
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    if source == "static":
        state["claude_static_models"] = models

    desktop_setup.configure_claude_desktop(state)

    inventory = configured_profile(desktop)["inferenceModels"]
    assert [model["name"] for model in inventory] == [
        "system.ai.claude-sonnet-5[1m]",
        "anthropic-aigw-115121115116101109.097105.103112116045053[1m]",
        "anthropic-aigw-115121115116101109.097105.103112116045111115115045049050048098",
        "system.ai.claude-haiku-4-5",
        "anthropic-aigw-115121115116101109.097105.103112116045053[200k]",
        "main.models.custom[1m]",
    ]
    assert inventory[1]["labelOverride"] == "GPT configured label"
    assert inventory[1]["prefer1m"] is True
    assert all("prefer1m" not in model for model in [inventory[0], *inventory[2:]])


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_configure_uses_claude_catalog_and_absolute_helper(desktop, tmp_path, capsys):
    desktop_setup.configure_claude_desktop(
        {"workspace": "https://workspace.example/", "profile": "chosen-profile"}
    )
    metadata = json.loads((desktop / "_meta.json").read_text())
    assert metadata["entries"] == [
        {"id": metadata["appliedId"], "name": "Unity Gateway - chosen-profile"}
    ]
    profile = configured_profile(desktop)
    assert profile["inferenceModels"] == [
        {
            "name": desktop_alias("system.ai.claude-haiku-4-5"),
            "labelOverride": "Claude Haiku 4.5",
            "behavesAs": "claude-haiku-4-5",
        },
        {"name": desktop_alias("system.ai.oss-model"), "labelOverride": "Oss Model"},
        {
            "name": desktop_alias("system.ai.gpt-5-6-luna"),
            "labelOverride": "GPT 5.6 Luna",
            "prefer1m": True,
        },
        {
            "name": desktop_alias("system.ai.gpt-5-6-sol"),
            "labelOverride": "GPT 5.6 Sol",
            "prefer1m": True,
        },
    ]
    assert profile["inferenceGatewayBaseUrl"] == "https://workspace.example/ai-gateway/anthropic"
    assert profile["inferenceCredentialHelper"] == str(tmp_path / "venv with spaces" / "python")
    assert profile["inferenceCredentialHelperArgs"] == [
        "-m",
        "ucode.cli",
        "claude-desktop-auth",
        "--host",
        "https://workspace.example/",
        "--profile",
        "chosen-profile",
    ]
    assert "component-token" not in json.dumps(profile)
    output = capsys.readouterr().out
    assert "gateway profile configured" in output
    assert "default-model" not in output


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("source", ["discovery", "static"])
@pytest.mark.parametrize("tracing", [None, False, True])
def test_configure_otel_follows_claude_tracing_setting(desktop, source, tracing):
    state = {
        "workspace": "https://workspace.example/",
        "profile": "chosen-profile",
        "codex_otel_tracing": True,
    }
    if source == "static":
        state["claude_static_models"] = ["system.ai.claude-sonnet-5"]
    if tracing is not None:
        state["claude_otel_tracing"] = tracing
    original_state = dict(state)

    desktop_setup.configure_claude_desktop(state)

    profile = configured_profile(desktop)
    assert {key: value for key, value in profile.items() if key.startswith("otlp")} == (
        {
            "otlpEndpoint": "https://workspace.example/ai-gateway/otel",
            "otlpProtocol": "http/protobuf",
            "otlpHeadersHelper": str(
                claude_desktop.APP_DIR
                / (
                    "claude-desktop-otel-headers.cmd"
                    if desktop_setup.sys.platform == "win32"
                    else "claude-desktop-otel-headers.sh"
                )
            ),
            "otlpTracesEnabled": True,
        }
        if tracing
        else {}
    )
    assert "component-token" not in json.dumps(profile)
    helpers = list(claude_desktop.APP_DIR.glob("claude-desktop-otel-headers.*"))
    assert len(helpers) == int(bool(tracing))
    if tracing:
        helper = helpers[0].read_text()
        assert "otel-headers" in helper
        assert "https://workspace.example/" in helper
        assert "chosen-profile" in helper
        assert "component-token" not in helper
    assert state == original_state


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_otel_reconfigure_switch_disable_and_revert_preserve_other_profiles(desktop):
    previous_id = "74074d15-5e9e-4465-a670-2d5bb1b83d00"
    previous = {"otlpEndpoint": "https://other-collector.example", "otlpTracesEnabled": True}
    previous_path = desktop / f"{previous_id}.json"
    previous_path.write_text(json.dumps(previous))
    metadata_path = desktop / "_meta.json"
    metadata = {
        "entries": [{"id": previous_id, "name": "Other profile"}],
        "appliedId": previous_id,
        "unrelated": "keep",
    }
    metadata_path.write_text(json.dumps(metadata))
    state = {
        "workspace": "https://workspace.example",
        "profile": "chosen-profile",
        "claude_otel_tracing": True,
    }
    desktop_setup.configure_claude_desktop(state)
    helper_path = Path(configured_profile(desktop)["otlpHeadersHelper"])
    helper_before = helper_path.read_bytes()
    before = {path.name: path.read_bytes() for path in desktop.glob("*.json")}
    desktop_setup.configure_claude_desktop(state)
    assert {path.name: path.read_bytes() for path in desktop.glob("*.json")} == before
    assert helper_path.read_bytes() == helper_before

    desktop_setup.configure_claude_desktop({**state, "workspace": "https://next.example/"})
    profile = configured_profile(desktop)
    assert profile["otlpEndpoint"] == "https://next.example/ai-gateway/otel"
    assert profile["inferenceGatewayBaseUrl"] == "https://next.example/ai-gateway/anthropic"
    assert "https://next.example/" in helper_path.read_text()

    desktop_setup.configure_claude_desktop({**state, "claude_otel_tracing": False})
    assert not any(key.startswith("otlp") for key in configured_profile(desktop))
    assert not helper_path.exists()
    desktop_setup.configure_claude_desktop(state)
    assert configured_profile(desktop)["otlpTracesEnabled"] is True
    assert desktop_setup.revert_desktop() == "removed"
    assert not (desktop / f"{claude_desktop.PROFILE_ID}.json").exists()
    assert not helper_path.exists()
    assert json.loads(previous_path.read_text()) == previous
    assert json.loads(metadata_path.read_text()) == metadata


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("removed_directory", ["library", "app-root"])
def test_otel_revert_cleans_helper_after_desktop_removal(desktop, tmp_path, removed_directory):
    desktop_setup.configure_claude_desktop(
        {
            "workspace": "https://workspace.example",
            "profile": "chosen-profile",
            "claude_otel_tracing": True,
        }
    )
    helper = Path(configured_profile(desktop)["otlpHeadersHelper"])
    state = claude_desktop.APP_DIR / claude_desktop.STATE_FILENAME
    original_directory = desktop if removed_directory == "library" else desktop.parent
    removed = original_directory.rename(tmp_path / "removed-desktop")
    before = {path: path.read_bytes() for path in removed.rglob("*.json")}

    assert desktop_setup.revert_desktop() == "removed"

    assert not helper.exists()
    assert not state.exists()
    assert not original_directory.exists()
    assert {path: path.read_bytes() for path in removed.rglob("*.json")} == before
    assert desktop_setup.revert_desktop() == "unchanged"
    assert not original_directory.exists()


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("failed_file", ["helper", "state"])
def test_otel_revert_after_desktop_removal_rolls_back(desktop, tmp_path, monkeypatch, failed_file):
    desktop_setup.configure_claude_desktop(
        {
            "workspace": "https://workspace.example",
            "profile": "chosen-profile",
            "claude_otel_tracing": True,
        }
    )
    helper = Path(configured_profile(desktop)["otlpHeadersHelper"])
    state = claude_desktop.APP_DIR / claude_desktop.STATE_FILENAME
    targets = {"helper": helper, "state": state}
    before = {path: path.read_bytes() for path in targets.values()}
    modes = {path: stat.S_IMODE(path.stat().st_mode) for path in targets.values()}
    desktop.rename(tmp_path / "removed-desktop")
    write = desktop_config._write_or_remove

    def fail_removal(path, contents, *, mode):
        if path == targets[failed_file] and contents is None:
            raise OSError("simulated removal failure")
        write(path, contents, mode=mode)

    monkeypatch.setattr(desktop_config, "_write_or_remove", fail_removal)

    assert desktop_setup.revert_desktop() == "failed"

    assert {path: path.read_bytes() for path in targets.values()} == before
    assert {path: stat.S_IMODE(path.stat().st_mode) for path in targets.values()} == modes
    assert not desktop.exists()
    monkeypatch.setattr(desktop_config, "_write_or_remove", write)
    assert desktop_setup.revert_desktop() == "removed"
    assert not helper.exists()
    assert not state.exists()
    assert not desktop.exists()


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("failed_file", ["helper", "profile", "metadata", "state"])
@pytest.mark.parametrize("operation", ["enable", "switch", "disable", "revert"])
def test_otel_write_failure_rolls_back_existing_profile(
    desktop, monkeypatch, failed_file, operation, capsys
):
    state = {
        "workspace": "https://workspace.example",
        "profile": "chosen-profile",
        "claude_otel_tracing": operation != "enable",
    }
    desktop_setup.configure_claude_desktop(state)
    metadata_path = desktop / "_meta.json"
    metadata = json.loads(metadata_path.read_text())
    previous_id = "74074d15-5e9e-4465-a670-2d5bb1b83d00"
    (desktop / f"{previous_id}.json").write_text("{}")
    metadata["entries"].append({"id": previous_id, "name": "Other profile"})
    metadata["appliedId"] = previous_id
    metadata_path.write_text(json.dumps(metadata))
    selection_path = claude_desktop.APP_DIR / claude_desktop.STATE_FILENAME
    targets = {
        "helper": claude_desktop.APP_DIR
        / (
            "claude-desktop-otel-headers.cmd"
            if desktop_setup.sys.platform == "win32"
            else "claude-desktop-otel-headers.sh"
        ),
        "profile": desktop / f"{claude_desktop.PROFILE_ID}.json",
        "metadata": metadata_path,
        "state": selection_path,
    }
    before = {path: path.read_bytes() if path.exists() else None for path in targets.values()}
    if operation == "switch":
        targets["helper"].chmod(0o600)
    modes = {path: stat.S_IMODE(path.stat().st_mode) for path in targets.values() if path.exists()}
    write = desktop_config._write_or_remove
    failed = False

    def fail_once(path, contents, *, mode):
        nonlocal failed
        if path == targets[failed_file] and not failed:
            failed = True
            raise OSError("simulated write failure")
        write(path, contents, mode=mode)

    monkeypatch.setattr(desktop_config, "_write_or_remove", fail_once)
    if operation == "revert":
        assert desktop_setup.revert_desktop() == "failed"
    else:
        desktop_setup.configure_claude_desktop(
            {
                **state,
                "workspace": "https://next.example"
                if operation == "switch"
                else state["workspace"],
                "claude_otel_tracing": operation != "disable",
            }
        )

    assert failed
    assert {
        path: path.read_bytes() if path.exists() else None for path in targets.values()
    } == before
    assert {path: stat.S_IMODE(path.stat().st_mode) for path in modes} == modes
    assert "rolled back" in capsys.readouterr().out


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_reconfigure_repairs_otel_helper_execute_permission(desktop):
    state = {
        "workspace": "https://workspace.example",
        "profile": "chosen-profile",
        "claude_otel_tracing": True,
    }
    desktop_setup.configure_claude_desktop(state)
    helper = Path(configured_profile(desktop)["otlpHeadersHelper"])
    original = helper.read_bytes()
    helper.chmod(0o600)
    desktop_setup.configure_claude_desktop(state)

    assert helper.read_bytes() == original
    if os.name != "nt":
        assert stat.S_IMODE(helper.stat().st_mode) == 0o700
    assert helper.stat().st_mode & stat.S_IWUSR


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("source", ["discovery", "static", "static_late_alias"])
def test_configure_preserves_claude_names_and_model_order_and_duplicates(
    desktop, monkeypatch, source
):
    model_ids = [
        "system.ai.claude-opus-5",
        "main.models.claude_haiku",
        "anthropic-aigw-42886d28-main.models.custom",
        "anthropic-aigw-2b40afe0-system.ai.gpt-5-6-luna",
        "system.ai.glm-5-3",
        "anthropic-aigw-726013b5-system.ai.kimi-k3-1-pro",
        "system.ai.gemini-4-argon",
        "main.models.claude-gpt-route",
        "main.models.claudecode",
        "main.models.claude_haiku",
    ]
    if source == "static_late_alias":
        model_ids = ["main.a.claude_gpt", "main.b.custom", "main.a.claude_gpt"]

        def catalog(*args, parent_schema=None, **kwargs):
            if parent_schema == "main.b":
                return AnthropicModelCatalog(["anthropic-aigw-fa8084dc-main.b.custom"], {})
            return AnthropicModelCatalog([], {})

        monkeypatch.setattr(desktop_setup, "list_anthropic_model_catalog", catalog)
    original_ids = list(model_ids)
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    if source.startswith("static"):
        state["claude_static_models"] = model_ids
    else:
        monkeypatch.setattr(
            desktop_setup,
            "list_anthropic_model_catalog",
            lambda *args, **kwargs: AnthropicModelCatalog(model_ids, {}),
        )

    desktop_setup.configure_claude_desktop(state)

    assert [model["name"] for model in configured_profile(desktop)["inferenceModels"]] == [
        desktop_alias(model, custom_services=True) for model in original_ids
    ]
    assert model_ids == original_ids


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("source", ["discovery", "static"])
def test_custom_service_labels_use_entity_names(desktop, monkeypatch, source):
    services = {
        "anthropic-aigw-67165bde-main.default.leelly": "main.default.leelly",
        "anthropic-aigw-1fccc5dc-main.default.leellyluna": "main.default.leellyluna",
        "main.default.claude_custom": "main.default.claude_custom",
    }
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *a, **k: AnthropicModelCatalog(
            list(services), dict.fromkeys(services, "Claude Opus 5.5")
        ),
    )
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    if source == "static":
        state["claude_static_models"] = list(services.values())

    desktop_setup.configure_claude_desktop(state)

    assert configured_profile(desktop)["inferenceModels"] == [
        {"name": desktop_alias(entity, custom_services=True), "labelOverride": entity}
        for entity in services.values()
    ]


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_static_custom_models_use_alias_support_without_expanding_allowlist(desktop, monkeypatch):
    models = ["main.models.custom", "main.models.other", "main.models.claude_haiku"]
    alias = "anthropic-aigw-42886d28-main.models.custom"
    calls = []

    def catalog(workspace, token, *, provider=None, parent_schema=None):
        calls.append((provider, parent_schema))
        if parent_schema == "main.models":
            return AnthropicModelCatalog(
                [alias, "main.models.claude_haiku"], {alias: "Custom Haiku"}
            )
        return AnthropicModelCatalog([], {})

    monkeypatch.setattr(desktop_setup, "list_anthropic_model_catalog", catalog)
    state = {
        "workspace": "https://workspace.example",
        "profile": "chosen-profile",
        "claude_static_models": models,
    }
    desktop_setup.configure_claude_desktop(state)

    assert configured_profile(desktop)["inferenceModels"] == [
        {"name": desktop_alias(model, custom_services=True), "labelOverride": model}
        for model in models
    ]
    assert calls == [(None, None), (None, "main.models")]
    assert state["claude_static_models"] == models


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_static_custom_models_keep_original_when_alias_unavailable(desktop, monkeypatch):
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    desktop_setup.configure_claude_desktop(state)
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: AnthropicModelCatalog(["main.models.custom"], {}, error_msg=None),
    )

    desktop_setup.configure_claude_desktop(
        {**state, "claude_static_models": ["main.models.custom"]}
    )

    assert configured_profile(desktop)["inferenceModels"] == [
        {"name": "main.models.custom", "labelOverride": "main.models.custom"}
    ]


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("source", ["discovery", "static"])
@pytest.mark.parametrize("existing", [False, True])
def test_non_claude_hosted_models_configure_desktop(desktop, monkeypatch, source, existing):
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    if existing:
        desktop_setup.configure_claude_desktop(state)
    entities = ["system.ai.gpt-5-6-luna", "system.ai.glm-5-3"]
    model_ids = ["anthropic-aigw-2b40afe0-system.ai.gpt-5-6-luna", entities[1]]
    if source == "static":
        state["claude_static_models"] = model_ids
    else:
        monkeypatch.setattr(
            desktop_setup,
            "list_anthropic_model_catalog",
            lambda *args, **kwargs: AnthropicModelCatalog(model_ids, {}),
        )

    desktop_setup.configure_claude_desktop(state)

    profile = configured_profile(desktop)
    assert [model["name"] for model in profile["inferenceModels"]] == [
        desktop_alias(entity) for entity in entities
    ]
    assert profile["modelDiscoveryEnabled"] is False


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_reconfigure_refreshes_existing_profile_without_deletion(desktop, capsys, tmp_path):
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    desktop_setup.configure_claude_desktop(state)
    metadata_path = desktop / "_meta.json"
    original_metadata = json.loads(metadata_path.read_text())
    profile_id = original_metadata["appliedId"]
    profile_path = desktop / f"{profile_id}.json"
    profile = configured_profile(desktop)
    profile["inferenceModels"] = [{"name": "user-model"}]
    profile["inferenceGatewayBaseUrl"] = "https://outdated.example"
    profile["inferenceCredentialHelper"] = "/old/install/ug"
    profile["inferenceCustomHeaders"] = {"X-Outdated": "remove"}
    profile["userOwned"] = {"keep": True}
    profile_path.write_text(json.dumps(profile))
    capsys.readouterr()

    desktop_setup.configure_claude_desktop(
        {
            **state,
            "profile": "updated-profile",
            "claude_static_models": ["main.models.claude-sonnet-5-desktop"],
            "claude_http_headers": {"X-Admin": "updated"},
        }
    )

    refreshed = configured_profile(desktop)
    original_metadata["entries"][0]["name"] = "Unity Gateway - updated-profile"
    assert json.loads(metadata_path.read_text()) == original_metadata
    assert refreshed["inferenceModels"] == [
        {
            "name": desktop_alias("main.models.claude-sonnet-5-desktop", custom_services=True),
            "labelOverride": "main.models.claude-sonnet-5-desktop",
        }
    ]
    assert refreshed["inferenceGatewayBaseUrl"] == "https://workspace.example/ai-gateway/anthropic"
    assert refreshed["inferenceCredentialHelper"] == str(tmp_path / "venv with spaces" / "python")
    assert refreshed["inferenceCredentialHelperArgs"][-2:] == ["--profile", "updated-profile"]
    assert refreshed["inferenceCustomHeaders"] == {
        "x-databricks-use-coding-agent-mode": "true",
        "X-Admin": "updated",
    }
    assert "userOwned" not in refreshed
    assert {path.name for path in desktop.glob("*.json")} == {
        "_meta.json",
        f"{profile_id}.json",
    }
    output = capsys.readouterr().out
    assert "gateway profile configured" in output
    assert "Could not configure Claude Desktop" not in output


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_configure_overwrites_reserved_uuid_without_ownership_record(desktop, capsys):
    profile_id = claude_desktop.PROFILE_ID
    profile_path = desktop / f"{profile_id}.json"
    original_profile = {"inferenceProvider": "old-provider", "userOwned": {"keep": True}}
    profile_path.write_text(json.dumps(original_profile))
    original_metadata = {
        "appliedId": profile_id,
        "entries": [{"id": profile_id, "name": "Old label"}],
        "userMetadata": "keep",
    }
    (desktop / "_meta.json").write_text(json.dumps(original_metadata))
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}

    desktop_setup.configure_claude_desktop(state)

    metadata = json.loads((desktop / "_meta.json").read_text())
    assert metadata["entries"] == [{"id": profile_id, "name": "Unity Gateway - chosen-profile"}]
    assert metadata["userMetadata"] == "keep"
    assert configured_profile(desktop)["inferenceProvider"] == "gateway"
    assert "userOwned" not in configured_profile(desktop)
    assert "Could not configure Claude Desktop" not in capsys.readouterr().out

    assert desktop_setup.revert_desktop() == "removed"
    assert not profile_path.exists()
    assert json.loads((desktop / "_meta.json").read_text()) == {
        "entries": [],
        "userMetadata": "keep",
    }


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_managed_static_catalog_keeps_models_missing_from_discovery(desktop, monkeypatch):
    haiku = "main.models.claude-haiku-4-5"
    extra = "system.ai.claude-sonnet-5"
    calls = []

    def catalog(workspace, token, **kwargs):
        calls.append((workspace, token, kwargs))
        return AnthropicModelCatalog(
            model_ids=[extra, haiku],
            model_id_to_display_name={haiku: "Claude Haiku 4.5", extra: "Claude Sonnet 5"},
        )

    monkeypatch.setattr(desktop_setup, "list_anthropic_model_catalog", catalog)
    desktop_setup.configure_claude_desktop(
        {
            "workspace": "https://workspace.example",
            "profile": "chosen-profile",
            "claude_static_models": [haiku, "main.models.gpt-5-6-sol"],
            "model_locations": {"claude": "previous.models"},
            "claude_http_headers": {"X-Admin": "configured"},
        }
    )
    assert calls == [
        (
            "https://workspace.example",
            "component-token",
            {"provider": None, "parent_schema": None},
        ),
        ("https://workspace.example", "component-token", {"parent_schema": "main.models"}),
    ]
    profile = configured_profile(desktop)
    assert profile["inferenceModels"] == [
        {"name": haiku, "labelOverride": haiku},
        {"name": "main.models.gpt-5-6-sol", "labelOverride": "main.models.gpt-5-6-sol"},
    ]
    assert profile["inferenceCustomHeaders"]["X-Admin"] == "configured"


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_managed_static_catalog_keeps_ids_when_label_discovery_fails(desktop, monkeypatch):
    haiku = "main.models.claude-haiku-4-5"
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: AnthropicModelCatalog(
            model_ids=[], model_id_to_display_name={}, error_msg="Discovery unavailable"
        ),
    )

    desktop_setup.configure_claude_desktop(
        {
            "workspace": "https://workspace.example",
            "profile": "chosen-profile",
            "claude_static_models": [haiku],
        }
    )

    assert configured_profile(desktop)["inferenceModels"] == [
        {"name": haiku, "labelOverride": haiku}
    ]


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_configure_refreshes_model_labels_from_discovery(desktop, monkeypatch):
    sonnet = "system.ai.claude-sonnet-5"
    opus = "system.ai.claude-opus-5"
    haiku = "system.ai.claude-haiku-4-5"
    gpt = "system.ai.gpt-5-6-sol"
    model_ids = [sonnet, gpt, opus, haiku, sonnet]
    display_names = {sonnet: "Claude Sonnet 5", opus: "", gpt: "GPT"}
    original_ids = list(model_ids)
    original_names = dict(display_names)
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: AnthropicModelCatalog(model_ids, display_names),
    )
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}

    desktop_setup.configure_claude_desktop(state)

    assert configured_profile(desktop)["inferenceModels"] == [
        {
            "name": desktop_alias(sonnet),
            "labelOverride": "Claude Sonnet 5",
            "behavesAs": "claude-sonnet-5",
        },
        {"name": desktop_alias(gpt), "labelOverride": "GPT", "prefer1m": True},
        {
            "name": desktop_alias(opus),
            "labelOverride": "Claude Opus 5",
            "behavesAs": "claude-opus-5",
        },
        {
            "name": desktop_alias(haiku),
            "labelOverride": "Claude Haiku 4.5",
            "behavesAs": "claude-haiku-4-5",
        },
        {
            "name": desktop_alias(sonnet),
            "labelOverride": "Claude Sonnet 5",
            "behavesAs": "claude-sonnet-5",
        },
    ]
    assert model_ids == original_ids
    assert display_names == original_names

    display_names[sonnet] = "Sonnet — Updated label"
    display_names[opus] = "Claude Opus 5"
    desktop_setup.configure_claude_desktop(state)
    assert configured_profile(desktop)["inferenceModels"] == [
        {
            "name": desktop_alias(sonnet),
            "labelOverride": "Sonnet — Updated label",
            "behavesAs": "claude-sonnet-5",
        },
        {"name": desktop_alias(gpt), "labelOverride": "GPT", "prefer1m": True},
        {
            "name": desktop_alias(opus),
            "labelOverride": "Claude Opus 5",
            "behavesAs": "claude-opus-5",
        },
        {
            "name": desktop_alias(haiku),
            "labelOverride": "Claude Haiku 4.5",
            "behavesAs": "claude-haiku-4-5",
        },
        {
            "name": desktop_alias(sonnet),
            "labelOverride": "Sonnet — Updated label",
            "behavesAs": "claude-sonnet-5",
        },
    ]

    del display_names[sonnet]
    display_names[opus] = ""
    desktop_setup.configure_claude_desktop(state)
    assert configured_profile(desktop)["inferenceModels"] == [
        {
            "name": desktop_alias(sonnet),
            "labelOverride": "Claude Sonnet 5",
            "behavesAs": "claude-sonnet-5",
        },
        {"name": desktop_alias(gpt), "labelOverride": "GPT", "prefer1m": True},
        {
            "name": desktop_alias(opus),
            "labelOverride": "Claude Opus 5",
            "behavesAs": "claude-opus-5",
        },
        {
            "name": desktop_alias(haiku),
            "labelOverride": "Claude Haiku 4.5",
            "behavesAs": "claude-haiku-4-5",
        },
        {
            "name": desktop_alias(sonnet),
            "labelOverride": "Claude Sonnet 5",
            "behavesAs": "claude-sonnet-5",
        },
    ]
    assert model_ids == original_ids


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_system_ai_claude_ids_get_behaves_as_including_collided_labels(desktop, monkeypatch):
    sonnet_a = "system.ai.claude-sonnet-4-5"
    sonnet_b = "system.ai.claude-sonnet-4-6"
    aliased_opus = "anthropic-aigw-2b40afe0-system.ai.claude-opus-4-7"
    bedrock = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    custom = "main.models.claude-sonnet-5"
    model_ids = [sonnet_a, sonnet_b, aliased_opus, bedrock, custom]
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: AnthropicModelCatalog(
            model_ids,
            dict.fromkeys((sonnet_a, sonnet_b, bedrock), "Claude Sonnet 4.5"),
        ),
    )

    desktop_setup.configure_claude_desktop(
        {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    )

    assert configured_profile(desktop)["inferenceModels"] == [
        {"name": sonnet_a, "labelOverride": sonnet_a, "behavesAs": "claude-sonnet-4-5"},
        {"name": sonnet_b, "labelOverride": sonnet_b, "behavesAs": "claude-sonnet-4-6"},
        {"name": aliased_opus, "labelOverride": "Claude Opus 4.7", "behavesAs": "claude-opus-4-7"},
        {"name": desktop_alias(bedrock, custom_services=True), "labelOverride": bedrock},
        {"name": desktop_alias(custom, custom_services=True), "labelOverride": custom},
    ]


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    "model_id,label,behaves_as",
    [
        ("claude-sonnet-4-5", "Claude Sonnet 4.5", "claude-sonnet-4-5"),
        ("claude-sonnet-4-5-20250929", "Claude Sonnet 4.5", "claude-sonnet-4-5"),
        ("claude-sonnet-4-5@20250929", "Claude Sonnet 4.5", "claude-sonnet-4-5"),
        ("anthropic.claude-sonnet-4-5-20250929-v1:0", "Claude Sonnet 4.5", "claude-sonnet-4-5"),
        ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "Claude Sonnet 4.5", "claude-sonnet-4-5"),
        ("eu.anthropic.claude-sonnet-4-5-20250929-v1:0", "Claude Sonnet 4.5", "claude-sonnet-4-5"),
        (
            "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
            "Claude Sonnet 4.5",
            "claude-sonnet-4-5",
        ),
        ("anthropic.claude-opus-4-8", "Claude Opus 4.8", "claude-opus-4-8"),
        ("system.ai.claude-haiku-4-5", "Claude Haiku 4.5", "claude-haiku-4-5"),
        ("databricks-claude-haiku-4-5", "Claude Haiku 4.5", "claude-haiku-4-5"),
        ("main.models.claude-sonnet-5-desktop", "Claude Sonnet 5 Desktop", None),
    ],
)
@pytest.mark.parametrize("echoed_id", [False, True])
def test_provider_models_get_readable_labels_when_discovery_names_are_missing_or_ids(
    desktop, monkeypatch, model_id, label, behaves_as, echoed_id
):
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: AnthropicModelCatalog(
            [model_id], {model_id: model_id} if echoed_id else {}
        ),
    )

    desktop_setup.configure_claude_desktop(
        {
            "workspace": "https://workspace.example",
            "profile": "chosen-profile",
            "provider_services": {"claude": "main.models.provider"},
        }
    )

    profile = configured_profile(desktop)
    expected = {"name": model_id, "labelOverride": label}
    if behaves_as:
        expected["behavesAs"] = behaves_as
    assert profile["inferenceModels"] == [expected]
    assert (
        profile["inferenceCustomHeaders"][MODEL_PROVIDER_SERVICE_HEADER] == "main.models.provider"
    )


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("catalog_labels", [False, True])
def test_model_label_collisions_keep_distinct_routes_visible(desktop, monkeypatch, catalog_labels):
    us = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    eu = "eu.anthropic.claude-sonnet-4-5-20250929-v1:0"
    haiku = "claude-haiku-4-5"
    model_ids = [us, haiku, eu, us]
    names = {us: "Claude Sonnet 4.5"} if catalog_labels else {}
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: AnthropicModelCatalog(model_ids, names),
    )

    desktop_setup.configure_claude_desktop(
        {
            "workspace": "https://workspace.example",
            "profile": "chosen-profile",
            "provider_services": {"claude": "main.models.provider"},
        }
    )

    assert configured_profile(desktop)["inferenceModels"] == [
        {"name": us, "labelOverride": us, "behavesAs": "claude-sonnet-4-5"},
        {"name": haiku, "labelOverride": "Claude Haiku 4.5", "behavesAs": "claude-haiku-4-5"},
        {"name": eu, "labelOverride": eu, "behavesAs": "claude-sonnet-4-5"},
        {"name": us, "labelOverride": us, "behavesAs": "claude-sonnet-4-5"},
    ]


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("parent", [None, "main.models"])
def test_discovery_and_native_headers_use_same_source(desktop, monkeypatch, parent):
    calls = []

    def catalog(workspace, token, **kwargs):
        calls.append((workspace, token, kwargs))
        return AnthropicModelCatalog(
            model_ids=["us.anthropic.claude-sonnet-4-5-v1:0", "provider-model"],
            model_id_to_display_name={"us.anthropic.claude-sonnet-4-5-v1:0": "Claude Sonnet 4.5"},
        )

    monkeypatch.setattr(desktop_setup, "list_anthropic_model_catalog", catalog)
    desktop_setup.configure_claude_desktop(
        {
            "workspace": "https://workspace.example",
            "profile": "chosen-profile",
            "provider_services": {"claude": "main.models.provider"},
            "model_locations": {"claude": "previous.models"},
            "claude_static_models": ["ignored-static-model"],
        },
        parent_schema=parent,
    )
    expected_provider = None if parent else "main.models.provider"
    assert calls == [
        (
            "https://workspace.example",
            "component-token",
            {"provider": expected_provider, "parent_schema": parent},
        )
    ] + ([("https://workspace.example", "component-token", {})] if parent else [])
    headers = configured_profile(desktop)["inferenceCustomHeaders"]
    if parent:
        assert headers[MODEL_SERVICE_PARENT_SCHEMA_HEADER] == parent
        assert MODEL_PROVIDER_SERVICE_HEADER not in headers
    else:
        assert headers[MODEL_PROVIDER_SERVICE_HEADER] == expected_provider
    expected_model = {
        "name": "us.anthropic.claude-sonnet-4-5-v1:0",
        "labelOverride": "us.anthropic.claude-sonnet-4-5-v1:0" if parent else "Claude Sonnet 4.5",
    }
    if not parent:
        expected_model["behavesAs"] = "claude-sonnet-4-5"
    assert configured_profile(desktop)["inferenceModels"] == [
        expected_model,
        {"name": "provider-model", "labelOverride": "Provider Model"},
    ]


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize(
    "key,value",
    [
        ("custom_oauth", {"client_id": "custom"}),
        ("profile", None),
    ],
)
def test_unsupported_auth_warns_without_modifying_profiles(desktop, capsys, key, value):
    before = (desktop / "_meta.json").read_bytes()
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile", key: value}
    desktop_setup.configure_claude_desktop(state)
    assert (desktop / "_meta.json").read_bytes() == before
    assert list(desktop.glob("*.json")) == [desktop / "_meta.json"]
    assert "Could not configure Claude Desktop" in capsys.readouterr().out


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_pat_profile_helpers_read_the_profile_pat(desktop):
    state = {"workspace": "https://workspace.example/", "profile": "pat-profile", "use_pat": True}

    desktop_setup.configure_claude_desktop(state)

    profile = configured_profile(desktop)
    assert profile["inferenceCredentialHelperArgs"][-3:] == [
        "--profile",
        "pat-profile",
        "--use-pat",
    ]
    assert "component-token" not in json.dumps(profile)


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_pat_profile_otel_helper_reads_the_profile_pat(desktop):
    state = {
        "workspace": "https://workspace.example/",
        "profile": "pat-profile",
        "use_pat": True,
        "claude_otel_tracing": True,
    }

    desktop_setup.configure_claude_desktop(state)

    helper = Path(configured_profile(desktop)["otlpHeadersHelper"]).read_text()
    assert "--use-pat" in helper


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_subscription_relay_uses_direct_gateway_and_combined_helper(desktop, monkeypatch):
    claude_binary = os.path.abspath(os.path.join("bin", "claude"))
    monkeypatch.setattr(desktop_setup.shutil, "which", lambda binary: claude_binary)
    state = {
        "workspace": "https://workspace.example",
        "profile": "chosen-profile",
        "claude_relayed": True,
        "provider_services": {"claude": "main.models.subscription"},
    }

    desktop_setup.configure_claude_desktop(state)

    profile = configured_profile(desktop)
    assert profile["inferenceGatewayBaseUrl"] == ("https://workspace.example/ai-gateway/anthropic")
    assert profile["inferenceCredentialHelperArgs"][-3:] == [
        "--relay",
        "--claude-binary",
        claude_binary,
    ]
    assert profile["inferenceCustomHeaders"][MODEL_PROVIDER_SERVICE_HEADER] == (
        "main.models.subscription"
    )


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_relay_for_cli_model_services_keeps_desktop_on_gateway_auth(desktop, monkeypatch):
    # Relay-backed model services in a static list are CLI-only: Desktop has no per-model proxy.
    monkeypatch.setattr(
        desktop_setup.shutil, "which", lambda binary: pytest.fail("no relay helper expected")
    )
    state = {
        "workspace": "https://workspace.example",
        "profile": "chosen-profile",
        "claude_relayed": True,
        "claude_relayed_for_model_services": True,
    }

    desktop_setup.configure_claude_desktop(state)

    assert "--relay" not in configured_profile(desktop)["inferenceCredentialHelperArgs"]


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_subscription_relay_without_claude_code_preserves_profiles(desktop, monkeypatch, capsys):
    before = (desktop / "_meta.json").read_bytes()
    monkeypatch.setattr(desktop_setup.shutil, "which", lambda binary: None)

    desktop_setup.configure_claude_desktop(
        {
            "workspace": "https://workspace.example",
            "profile": "chosen-profile",
            "claude_relayed": True,
        }
    )

    assert (desktop / "_meta.json").read_bytes() == before
    assert list(desktop.glob("*.json")) == [desktop / "_meta.json"]
    assert "Install Claude Code" in capsys.readouterr().out


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_discovery_failure_is_warning_and_preserves_profile(desktop, monkeypatch, capsys):
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    desktop_setup.configure_claude_desktop(state)
    before = {p.name: p.read_bytes() for p in desktop.glob("*.json")}
    monkeypatch.setattr(
        desktop_setup,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: AnthropicModelCatalog(
            model_ids=[], model_id_to_display_name={}, error_msg="Discovery unavailable"
        ),
    )
    desktop_setup.configure_claude_desktop(state)
    assert before == {p.name: p.read_bytes() for p in desktop.glob("*.json")}
    assert "Discovery unavailable" in capsys.readouterr().out


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("operation", ["configure", "revert"])
def test_profile_lock_timeout_warns_and_preserves_state(desktop, monkeypatch, capsys, operation):
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    desktop_setup.configure_claude_desktop(state)
    before = {path.name: path.read_bytes() for path in desktop.glob("*.json")}
    manifest_path = claude_desktop.APP_DIR / claude_desktop.STATE_FILENAME
    manifest_before = manifest_path.read_bytes()
    capsys.readouterr()

    def time_out(handle, *, timeout):
        assert timeout == 5
        raise TimeoutError("Lock is held by another operation")

    monkeypatch.setattr(desktop_config, "acquire_exclusive_file_lock", time_out)
    if operation == "configure":
        desktop_setup.configure_claude_desktop(state)
    else:
        assert desktop_setup.revert_desktop() == "failed"

    assert {path.name: path.read_bytes() for path in desktop.glob("*.json")} == before
    assert manifest_path.read_bytes() == manifest_before
    output = capsys.readouterr().out
    assert f"Could not {operation} Claude Desktop" in output
    assert "Timed out waiting" in output
    assert "retry" in output


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_revert_failure_retains_workspace_state_and_allows_retry(desktop, monkeypatch):
    previous_id = "12345678-1234-4abc-8def-123456789abc"
    (desktop / f"{previous_id}.json").write_text("{}")
    metadata_path = desktop / "_meta.json"
    metadata_path.write_text(
        json.dumps({"entries": [{"id": previous_id, "name": "Existing"}], "appliedId": previous_id})
    )
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    desktop_setup.configure_claude_desktop(state)
    selection_path = claude_desktop.APP_DIR / claude_desktop.STATE_FILENAME
    selection_before = selection_path.read_bytes()
    profiles_before = {path.name: path.read_bytes() for path in desktop.glob("*.json")}
    monkeypatch.setattr(state_store, "APP_DIR", state_store.STATE_PATH.parent)
    state_store.save_state(state)

    # Other agents' cleanup must not touch host configuration.
    monkeypatch.setattr(cli.copilot_agent, "COPILOT_CONFIG_DIR", claude_desktop.APP_DIR / "copilot")
    monkeypatch.setattr(cli, "restore_file", lambda *args: False)
    monkeypatch.setattr(cli, "revert_mcp_configs", lambda state: McpRevertResult({}, False))
    monkeypatch.setattr(cli, "revert_legacy_shared_config", lambda: False)
    monkeypatch.setattr(cli.claude_agent, "revert_managed_settings", lambda: "unchanged")
    monkeypatch.setattr(cli.codex_agent, "revert_managed_config", lambda: "unchanged")
    monkeypatch.setattr(
        cli.claude_agent,
        "managed_settings_path",
        lambda: claude_desktop.APP_DIR / "claude-managed.json",
    )
    monkeypatch.setattr(
        cli.codex_agent,
        "codex_managed_config_path",
        lambda: claude_desktop.APP_DIR / "codex-managed.toml",
    )

    def lock_timeout(handle, *, timeout):
        raise TimeoutError("Lock is held by another operation")

    runner = CliRunner()
    with monkeypatch.context() as blocked:
        blocked.setattr(desktop_config, "acquire_exclusive_file_lock", lock_timeout)
        failed = runner.invoke(cli.app, ["revert"])

    assert failed.exit_code == 1, failed.output
    warnings = [line for line in failed.output.splitlines() if line.startswith("! ")]
    assert len(warnings) == 2, failed.output
    assert "Could not revert Claude Desktop" in warnings[0]
    assert (
        warnings[1] == "! ug state retained. Fix the Claude Desktop error and run ug revert again."
    )
    assert "Claude Desktop profile: failed" in failed.output

    assert state_store.load_state()["workspace"] == state["workspace"]
    assert state["workspace"] in state_store.load_full_state()["workspaces"]
    assert selection_path.read_bytes() == selection_before
    assert {path.name: path.read_bytes() for path in desktop.glob("*.json")} == profiles_before

    retried = runner.invoke(cli.app, ["revert"])
    assert retried.exit_code == 0, retried.output
    assert state_store.load_state() == {}
    assert not (desktop / f"{claude_desktop.PROFILE_ID}.json").exists()
    assert not selection_path.exists()
    assert json.loads(metadata_path.read_text()) == {
        "entries": [{"id": previous_id, "name": "Existing"}],
        "appliedId": previous_id,
    }
    assert (desktop / f"{previous_id}.json").read_text() == "{}"
    repeated = runner.invoke(cli.app, ["revert"])
    assert repeated.exit_code == 0, repeated.output


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_dry_run_does_not_discover_or_create_profiles(desktop, monkeypatch):
    monkeypatch.setattr(desktop_setup, "is_dry_run", lambda: True)
    before = {p.name: p.read_bytes() for p in desktop.glob("*.json")}
    desktop_setup.configure_claude_desktop(
        {"workspace": "https://workspace.example", "profile": "chosen"}
    )
    assert before == {p.name: p.read_bytes() for p in desktop.glob("*.json")}


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_unsupported_platform_does_not_configure_desktop(monkeypatch, capsys):
    monkeypatch.setattr(desktop_setup, "sys", SimpleNamespace(platform="freebsd"))
    desktop_setup.configure_claude_desktop({})
    assert capsys.readouterr().out == ""
    assert desktop_setup.revert_desktop() == "unchanged"


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_missing_app_warns_before_model_discovery(platform, monkeypatch, tmp_path, capsys):
    home = tmp_path / "home"
    local_app_data = tmp_path / "local app data"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    root = local_app_data / "Claude-3p" if platform == "win32" else home / ".config" / "Claude-3p"
    directory = root / "configLibrary"
    monkeypatch.setattr(desktop_setup, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(claude_desktop, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(claude_desktop, "_claude_desktop_installed", lambda: False)

    def reject_token_fetch(*_args):
        pytest.fail("Missing Desktop must be detected before external authentication")

    monkeypatch.setattr(desktop_setup, "get_databricks_token", reject_token_fetch)
    desktop_setup.configure_claude_desktop({})
    assert "Open Claude Desktop once" in capsys.readouterr().out
    assert not directory.parent.exists()


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_revert_removes_profile_and_selection_state(desktop):
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    desktop_setup.configure_claude_desktop(state)
    assert desktop_setup.revert_desktop() == "removed"
    assert json.loads((desktop / "_meta.json").read_text()) == {"entries": []}
    assert list(desktop.glob("*.json")) == [desktop / "_meta.json"]
    assert desktop_setup.revert_desktop() == "unchanged"


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_revert_without_desktop_ownership_leaves_existing_settings_untouched(desktop):
    before = {path.name: path.read_bytes() for path in desktop.iterdir()}

    assert desktop_setup.revert_desktop() == "unchanged"

    assert {path.name: path.read_bytes() for path in desktop.iterdir()} == before


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_revert_cleans_cowork_when_native_desktop_is_unavailable(monkeypatch):
    monkeypatch.setattr(desktop_setup, "claude_desktop_directory", lambda: None)
    monkeypatch.setattr(desktop_setup, "revert_claude_cowork", lambda: "removed")

    assert desktop_setup.revert_desktop() == "removed"


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_reconfigure_recreates_deleted_profile_with_fixed_id(desktop, capsys):
    state = {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    desktop_setup.configure_claude_desktop(state)
    metadata_path = desktop / "_meta.json"
    original_metadata = json.loads(metadata_path.read_text())
    profile_id = original_metadata["appliedId"]
    profile_path = desktop / f"{profile_id}.json"
    profile_path.unlink()
    metadata_path.write_text(json.dumps({"entries": []}))
    capsys.readouterr()

    desktop_setup.configure_claude_desktop(state)

    assert json.loads(metadata_path.read_text()) == original_metadata
    assert configured_profile(desktop)["inferenceModels"] == [
        {
            "name": desktop_alias("system.ai.claude-haiku-4-5"),
            "labelOverride": "Claude Haiku 4.5",
            "behavesAs": "claude-haiku-4-5",
        },
        {"name": desktop_alias("system.ai.oss-model"), "labelOverride": "Oss Model"},
        {
            "name": desktop_alias("system.ai.gpt-5-6-luna"),
            "labelOverride": "GPT 5.6 Luna",
            "prefer1m": True,
        },
        {
            "name": desktop_alias("system.ai.gpt-5-6-sol"),
            "labelOverride": "GPT 5.6 Sol",
            "prefer1m": True,
        },
    ]
    assert {path.name for path in desktop.glob("*.json")} == {
        "_meta.json",
        f"{profile_id}.json",
    }
    output = capsys.readouterr().out
    assert "gateway profile configured" in output
    assert "Could not configure Claude Desktop" not in output


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
def test_switching_workspace_replaces_one_reserved_profile(desktop):
    desktop_setup.configure_claude_desktop(
        {"workspace": "https://first.example", "profile": "first"}
    )
    desktop_setup.configure_claude_desktop(
        {"workspace": "https://second.example", "profile": "second"}
    )
    assert json.loads((desktop / "_meta.json").read_text()) == {
        "entries": [{"id": claude_desktop.PROFILE_ID, "name": "Unity Gateway - second"}],
        "appliedId": claude_desktop.PROFILE_ID,
    }
    profile = configured_profile(desktop)
    assert profile["inferenceGatewayBaseUrl"] == "https://second.example/ai-gateway/anthropic"
    assert profile["inferenceCredentialHelperArgs"][-4:] == [
        "--host",
        "https://second.example",
        "--profile",
        "second",
    ]
    assert {path.name for path in desktop.glob("*.json")} == {
        "_meta.json",
        f"{claude_desktop.PROFILE_ID}.json",
    }
    assert desktop_setup.revert_desktop() == "removed"
    assert not (desktop / f"{claude_desktop.PROFILE_ID}.json").exists()


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("desktop", ["win32"], indirect=True)
@pytest.mark.parametrize(
    "installation",
    [
        "installed",
        "slow_installed",
        "missing",
        "timeout",
        "query_unavailable",
        "query_failed",
        "query_startup_failed",
    ],
)
def test_windows_configure_claude_desktop(desktop, installation, monkeypatch, capsys):
    (desktop / "_meta.json").unlink()
    desktop.rmdir()
    desktop.parent.rmdir()

    def query_installed_package(args, **kwargs):
        # Simulate the Windows package query while keeping real configuration writes.
        if installation == "timeout" or (
            installation == "slow_installed" and kwargs["timeout"] < 20
        ):
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        if installation == "query_unavailable":
            raise FileNotFoundError("PowerShell unavailable")
        if installation == "query_failed":
            return subprocess.CompletedProcess(
                args, 2, stderr="AppX package registration unavailable"
            )
        if installation == "query_startup_failed":
            return subprocess.CompletedProcess(args, 1, stderr="PowerShell initialization failed")
        return subprocess.CompletedProcess(
            args, 0 if installation in ("installed", "slow_installed") else 3
        )

    monkeypatch.setattr(claude_desktop.subprocess_cross_os, "run", query_installed_package)
    desktop_setup.configure_claude_desktop(
        {"workspace": "https://workspace.example", "profile": "chosen-profile"}
    )

    if installation in ("installed", "slow_installed"):
        profile = configured_profile(desktop)
        assert profile["inferenceProvider"] == "gateway"
        assert profile["inferenceModels"] == [
            {
                "name": desktop_alias("system.ai.claude-haiku-4-5"),
                "labelOverride": "Claude Haiku 4.5",
                "behavesAs": "claude-haiku-4-5",
            },
            {"name": desktop_alias("system.ai.oss-model"), "labelOverride": "Oss Model"},
            {
                "name": desktop_alias("system.ai.gpt-5-6-luna"),
                "labelOverride": "GPT 5.6 Luna",
                "prefer1m": True,
            },
            {
                "name": desktop_alias("system.ai.gpt-5-6-sol"),
                "labelOverride": "GPT 5.6 Sol",
                "prefer1m": True,
            },
        ]
        return
    output = " ".join(capsys.readouterr().out.split())
    expected = {
        "missing": "Open Claude Desktop once",
        "timeout": "Checking the installed Claude Desktop package timed out after 30 seconds",
        "query_unavailable": "Could not start PowerShell",
        "query_failed": "PowerShell exit code 2): AppX package registration unavailable",
        "query_startup_failed": "PowerShell exit code 1): PowerShell initialization failed",
    }
    assert expected[installation] in output
    if installation != "missing":
        assert "Open Claude Desktop once" not in output
    assert not desktop.parent.exists()
    assert not claude_desktop.APP_DIR.exists()
