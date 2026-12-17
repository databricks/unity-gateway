"""Hermetic demo contracts; all gateway responses and token streams are synthetic."""

from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from ucode.constants import SMART_ROUTING_CONFIG_KEYS, SMART_ROUTING_ENV_KEYS
from ucode.smart_routing.demo import content
from ucode.smart_routing.demo.accounting import StreamAccounting, activity, event_from_line
from ucode.smart_routing.demo.content import DemoSource, copy_project, git, inside, load_manifest
from ucode.smart_routing.demo.preflight import HarnessInventory, preflight
from ucode.smart_routing.demo.runner import child_environment, launch_argv
from ucode.smart_routing.pricing import ModelPrice, model_key

FIXTURE = Path(__file__).parent / "fixtures" / "smart_router_demo"
PRICES = {
    "main": ModelPrice(Decimal(5), Decimal(25), Decimal("0.5"), Decimal("6.25"), Decimal(10)),
    "cheap": ModelPrice(Decimal(1), Decimal(5), Decimal("0.1"), Decimal("1.25"), Decimal(2)),
}


class FakeGateway:
    """The gateway boundary only; production parsing, preflight and runner stay real."""

    def __init__(self, **_kwargs):
        self.main = "system.ai.main"
        self.defaults = ["system.ai.main"]
        self.routes = ["system.ai.main", "system.ai.cheap"]
        self.listed = list(self.routes)
        self.rates = dict(PRICES)
        self.ready = True
        self.validation = {
            "is_supported": True,
            "eligible_route_options": [{"model": value} for value in self.routes],
            "available_route_options": [{"model": "system.ai.cheap", "harness": "claude_code"}],
        }
        self.validation_error = None
        self.probe_errors = {}
        self.probes = []
        self.harnesses = []

    def prepare_workspace(self, **kwargs):
        self.workspace_info = {
            "workspace": "https://workspace.invalid",
            "profile": "workspace-profile",
            "auth_type": "CLI OAuth",
            "resolution": "state.json current_workspace",
            "signed_in": True,
        }
        return self.workspace_info

    def source(self, harness, model=None):
        from ucode.smart_routing.demo.configuration import SourceConfiguration

        return SourceConfiguration(
            harness,
            "system.ai",
            True,
            ["ug", "configure", "--agent", harness, "--model-location", "system.ai"],
        )

    def hosted(self, model):
        return True, "Databricks-hosted fixture."

    def routing_ready(self, harness):
        return True, "Fixture permits routing hooks."

    def tagging_supported(self, harness):
        return True

    def reconfigure(self, harness):
        raise AssertionError("Compatible source must not reconfigure.")

    def inventory(self, harness, model):
        self.harnesses.append(harness)
        return HarnessInventory(
            "test 1.0.0",
            self.ready,
            "https://workspace.invalid",
            model or self.main,
            self.defaults if harness == "claude" else [],
            self.routes,
            self.listed,
        )

    def prices(self, models):
        return self.rates

    def probe(self, harness, model):
        self.probes.append((harness, model))
        return self.probe_errors.get(model)

    def validate(self, harness, models):
        return self.validation, self.validation_error


@pytest.fixture
def manifest():
    return load_manifest(FIXTURE)


@pytest.fixture
def fixture_copy(tmp_path):
    target = tmp_path / "content"
    shutil.copytree(FIXTURE, target)
    return target


def test_manifest_selection(manifest):
    assert manifest.name == "fixture-demo"
    assert manifest.python_min == (3, 10)
    assert [t.id for t in manifest.select()] == ["fix"]
    assert [t.id for t in manifest.select("trace,fix,trace")] == ["trace", "fix"]
    assert len(manifest.select(all_tasks=True)) == 2
    for selection in ("", "missing", "../escape"):
        with pytest.raises(ValueError):
            manifest.select(selection)
    with pytest.raises(ValueError):
        manifest.select("fix", all_tasks=True)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("schema_version = 1", "schema_version = 2"),
        ('project_dir = "project"', 'project_dir = "../project"'),
        ('python_min = "3.10"', 'python_min = "not-python"'),
        ('kind = "fix"', 'kind = "rewrite"'),
        ('size = "S"', 'size = "XL"'),
        ("max_turns = 5", "max_turns = 0"),
        ("timeout_seconds = 10", "timeout_seconds = -1"),
        ("estimate_usd = 0.01", "estimate_usd = nan"),
        ("estimate_usd = 0.01", "estimate_usd = true"),
        ('default_tasks = ["fix"]', 'default_tasks = ["absent"]'),
        ('id = "fix"', 'id = "../fix"'),
    ],
)
def test_manifest_rejects_invalid_values(fixture_copy, before, after):
    path = fixture_copy / "manifest.toml"
    path.write_text(path.read_text().replace(before, after))
    with pytest.raises(ValueError):
        load_manifest(fixture_copy)


def test_manifest_duplicate_task_ids(fixture_copy):
    path = fixture_copy / "manifest.toml"
    path.write_text(path.read_text().replace('id = "trace"', 'id = "fix"'))
    with pytest.raises(ValueError, match="distinct"):
        load_manifest(fixture_copy)


def test_manifest_rejects_non_table_harness(fixture_copy):
    path = fixture_copy / "manifest.toml"
    path.write_text(path.read_text().replace("[harness.claude]", '[harness]\nclaude = "invalid"'))
    with pytest.raises(ValueError, match="harness.claude"):
        load_manifest(fixture_copy)


def test_manifest_missing_prompt(fixture_copy):
    (fixture_copy / "tasks" / "trace" / "prompt.md").unlink()
    with pytest.raises(ValueError, match="prompt"):
        load_manifest(fixture_copy)


def test_source_local_has_no_implicit_copy(tmp_path):
    source = DemoSource.open(tmp_path / "unused", str(FIXTURE))
    assert source.root == FIXTURE.resolve()
    assert not (tmp_path / "unused").exists()
    copy_project(source.root / "project", tmp_path / "arm")
    assert (tmp_path / "arm" / "answer.py").is_file()
    assert not (tmp_path / "arm" / "verifiers").exists()
    with pytest.raises(ValueError, match="git ref"):
        DemoSource.open(tmp_path / "unused", str(FIXTURE), "main")


def test_unreleased_installed_source_is_actionable(tmp_path, monkeypatch):
    monkeypatch.setattr(content, "development_source", lambda: None)
    monkeypatch.setattr(content, "installed_version", lambda: "1.2.3+4.gabcdef")
    with pytest.raises(ValueError, match="unreleased"):
        DemoSource.open(tmp_path / "unused")


def test_development_source_uses_checkout_in_place(tmp_path):
    local = content.development_source()
    assert local is not None and local.name == "smart-router"
    source = DemoSource.open(tmp_path / "unused")
    assert source.development and not source.remote
    assert source.root == local
    assert not (tmp_path / "unused").exists()


@pytest.mark.parametrize(
    "version,tag", [("0.2.3", "v0.2.3"), ("0.2.3rc1", "v0.2.3rc1"), ("1.0.0a2", "v1.0.0a2")]
)
def test_release_tag_matches_release_workflow(version, tag):
    assert content.release_tag(version) == tag


def test_paths_and_symlinks_do_not_expose_private_content(fixture_copy, tmp_path):
    for relative in ("../outside", str(tmp_path)):
        with pytest.raises(ValueError):
            inside(fixture_copy, relative)
    try:
        (fixture_copy / "project" / "leak").symlink_to(
            fixture_copy / "verifiers", target_is_directory=True
        )
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Creating symlinks requires Windows developer mode or privilege.")
        raise
    with pytest.raises(ValueError, match="Symlinks"):
        copy_project(fixture_copy / "project", tmp_path / "arm")


@pytest.fixture
def bare_repo(fixture_copy, tmp_path):
    repo = tmp_path / "repository"
    nested = repo / "demo" / "smart-router"
    nested.parent.mkdir(parents=True)
    shutil.copytree(fixture_copy, nested)
    fixture_copy = nested
    (fixture_copy / "solutions").mkdir()
    (fixture_copy / "solutions" / "secret.txt").write_text("Never fetch this answer blob.")
    (fixture_copy / "verifiers" / "_support.py").write_text("SUPPORT = True\n")
    git(repo, "init", "--quiet")
    git(repo, "add", "--all")
    git(
        fixture_copy,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        "Fixture",
    )
    commit = git(fixture_copy, "rev-parse", "HEAD")
    git(fixture_copy, "tag", "v1.2.3")
    secret = git(fixture_copy, "rev-parse", "HEAD:demo/smart-router/solutions/secret.txt")
    bare = tmp_path / "bare.git"
    from ucode.os_compatibility.subprocess_cross_os import run

    run(
        [content.executable("git"), "clone", "--bare", str(repo), str(bare)],
        check=True,
        capture_output=True,
    )
    git(bare, "config", "uploadpack.allowFilter", "true")
    git(bare, "config", "uploadpack.allowAnySHA1InWant", "true")
    return bare.as_uri(), commit, secret


def _object_ids(root):
    return set(
        git(root, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").splitlines()
    )


def test_git_source_defers_all_verifiers_and_never_fetches_solution_blob(bare_repo, tmp_path):
    url, commit, secret = bare_repo
    source = DemoSource.open(tmp_path / "checkout", url, commit)
    assert source.commit == commit
    assert (source.root / "manifest.toml").is_file()
    assert not (source.root / "fake_agent.py").exists()
    assert not (source.root / "verifiers").exists()
    assert not (source.root / "solutions").exists()
    assert secret not in _object_ids(source.root)
    source.fetch_verifiers()
    assert (source.root / "verifiers" / "fix" / "verify.py").is_file()
    assert (source.root / "verifiers" / "_support.py").is_file()
    assert not (source.root / "solutions").exists()
    assert secret not in _object_ids(source.root)


def test_installed_source_verifies_release_tag_commit(bare_repo, tmp_path, monkeypatch):
    url, commit, _ = bare_repo
    monkeypatch.setattr(content, "development_source", lambda: None)
    monkeypatch.setattr(content, "DEMO_REPO_URL", url)
    monkeypatch.setattr(content, "installed_version", lambda: "1.2.3")
    source = DemoSource.open(tmp_path / "checkout")
    assert source.commit == commit
    assert source.ref == "v1.2.3"
    assert source.root == tmp_path / "checkout" / "demo" / "smart-router"
    assert not (source.root / "verifiers").exists()


def test_missing_release_tag_fails_preflight(bare_repo, tmp_path, monkeypatch):
    url, _, _ = bare_repo
    monkeypatch.setattr(content, "development_source", lambda: None)
    monkeypatch.setattr(content, "DEMO_REPO_URL", url)
    monkeypatch.setattr(content, "installed_version", lambda: "9.9.9")
    with pytest.raises(ValueError, match="v9.9.9.*does not exist"):
        DemoSource.open(tmp_path / "checkout")


def test_child_environment_is_clean_and_does_not_mutate_parent():
    parent = dict.fromkeys((*SMART_ROUTING_ENV_KEYS, *SMART_ROUTING_CONFIG_KEYS), "inherited")
    parent.update(
        {
            "SMART_ROUTER_CONFIG_VERSION": "inherited",
            "UCODE_SESSION_ENV_FILE": "/parent/session",
            "ENABLE_SMART_ROUTER_ORCHESTRATOR": "1",
            "CLAUDECODE": "1",
            "CLAUDE_CODE_SESSION_ID": "parent",
            "UCODE_SMART_ROUTER_ROOT_MODEL": "parent",
            "ISAAC_LAUNCH_MODE": "omni",
            "CLAUDE_CONFIG_DIR": "/native/config",
            "HOME": "/home/demo",
            "PATH": "/bin",
            "KEEP_ME": "yes",
        }
    )
    snapshot = dict(parent)
    child = child_environment(parent, "run", "off", "fix")
    assert parent == snapshot
    assert not any(
        key in child
        for key in (
            *SMART_ROUTING_ENV_KEYS,
            *SMART_ROUTING_CONFIG_KEYS,
            "UCODE_SESSION_ENV_FILE",
            "CLAUDECODE",
            "ISAAC_LAUNCH_MODE",
        )
    )
    assert child["KEEP_ME"] == "yes"
    assert child["CLAUDE_CONFIG_DIR"] == "/native/config"
    assert child["PATH"].split(os.pathsep)[0] == str(Path(sys.executable).parent)
    assert "AI_GATEWAY_REQUEST_TAGS" not in child
    assert json.loads(child["UG_HEADERS"].partition(": ")[2])["demo_arm"] == "off"


def test_claude_launch_arms_only_differ_in_routing_flag(manifest):
    harness = "claude"
    task = manifest.tasks[0]
    off = launch_argv(harness, "off", task, "custom.main")
    on = launch_argv(harness, "on", task, "custom.main")
    assert off[:4] == [sys.executable, "-m", "ucode.entrypoint", harness]
    assert "--disable-smart-routing" in off
    assert on == [
        "--enable-smart-routing" if arg == "--disable-smart-routing" else arg for arg in off
    ]
    assert off[off.index("--model") + 1] == "custom.main"
    assert off[off.index("--max-turns") + 1] == str(task.max_turns)
    assert off[off.index("--output-format") + 1] == "stream-json"
    assert "--model" not in launch_argv(harness, "on", task)


def message(identifier, model="system.ai.main", parent=None, **usage):
    return {
        "type": "assistant",
        "parent_tool_use_id": parent,
        "message": {"id": identifier, "model": model, "usage": usage, "content": []},
    }


def result_event(*events, **extra):
    """A terminal fixture built from declared request data, not the accounting subject."""
    latest = {event["message"]["id"]: event["message"] for event in events}
    totals = {}
    for message_data in latest.values():
        row = totals.setdefault(
            message_data["model"],
            dict.fromkeys(
                ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"),
                0,
            ),
        )
        for target, source in (
            ("inputTokens", "input_tokens"),
            ("outputTokens", "output_tokens"),
            ("cacheReadInputTokens", "cache_read_input_tokens"),
            ("cacheCreationInputTokens", "cache_creation_input_tokens"),
        ):
            row[target] += message_data["usage"].get(source, 0)
    return {"type": "result", "subtype": "success", "modelUsage": totals, **extra}


def test_stream_accounting_dedup_subagents_and_gateway_cache_rates():
    accounting = StreamAccounting(PRICES)
    root = message(
        "root",
        input_tokens=100,
        output_tokens=20,
        cache_read_input_tokens=10,
        cache_creation_input_tokens=15,
        cache_creation={"ephemeral_5m_input_tokens": 5, "ephemeral_1h_input_tokens": 10},
    )
    root["message"]["content"] = [{"type": "tool_use", "name": "Agent", "id": "spawn"}]
    child = message("child", "system.ai.cheap", parent="spawn", input_tokens=100, output_tokens=20)
    for event in (
        root,
        root,
        child,
        child,
        {
            "type": "user",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": "spawn", "content": "done"}]
            },
        },
        result_event(root, child, total_cost_usd=999),
    ):
        accounting.add(event)
    summary = accounting.summary()
    expected = (100 * 5 + 20 * 25 + 10 * 0.5 + 5 * 6.25 + 10 * 10 + 100 * 1 + 20 * 5) / 1_000_000
    assert summary["cost_usd"] == pytest.approx(expected)
    assert summary["harness_reference_cost_usd"] == 999
    assert summary["tokens"] == 265
    assert set(summary["models"]) == {"main", "cheap"}
    assert not summary["partial"]


def test_stream_usage_snapshot_update_does_not_double_count():
    accounting = StreamAccounting(PRICES)
    first = message("same", input_tokens=10, output_tokens=0)
    final = message("same", input_tokens=10, output_tokens=20)
    accounting.add(first)
    accounting.add(final)
    accounting.add(result_event(final))
    assert accounting.summary()["tokens"] == 30
    assert accounting.summary()["cost_usd"] == pytest.approx(0.00055)


@pytest.mark.parametrize(
    "usage,missing",
    [
        ({"input_tokens": 20, "mystery_tokens": 7}, "mystery_tokens"),
        ({"input_tokens": 20, "cache_creation_input_tokens": 7}, "cache_write_unknown_ttl"),
        ({"cache_read_input_tokens": 7}, "cache_read"),
    ],
)
def test_unpriced_classes_are_visible_and_no_false_savings(usage, missing):
    accounting = StreamAccounting({"main": ModelPrice(input=Decimal(1), output=Decimal(2))})
    event = message("id", **usage)
    accounting.add(event)
    accounting.add(result_event(event))
    summary = accounting.summary()
    assert summary["cost_usd"] is None and summary["partial"]
    assert missing in {row["token_class"] for row in summary["unpriced"]}


def test_missing_subagent_usage_is_partial():
    accounting = StreamAccounting(PRICES)
    event = message("root", input_tokens=20)
    event["message"]["content"] = [{"type": "tool_use", "name": "Agent", "id": "spawn"}]
    accounting.add(event)
    missing = message("child", "system.ai.cheap", parent="spawn", input_tokens=10, output_tokens=2)
    accounting.add(result_event(event, missing))
    assert accounting.summary()["partial"]
    assert any("subagent" in value for value in accounting.summary()["warnings"])


def test_codex_exec_cached_input_is_not_charged_twice_and_is_partial():
    accounting = StreamAccounting(PRICES, "codex", "system.ai.main")
    accounting.add({"type": "thread.started", "thread_id": "thread"})
    accounting.add(
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 20},
        }
    )
    summary = accounting.summary()
    assert summary["known_cost_usd"] == pytest.approx((60 * 5 + 40 * 0.5 + 20 * 25) / 1_000_000)
    assert summary["cost_usd"] is None and summary["partial"]
    assert summary["tokens"] == 120
    assert summary["session_id"] == "thread"


def test_activity_shows_spawn_model_and_tools():
    event = message("root")
    event["message"]["content"] = [
        {
            "type": "tool_use",
            "name": "Agent",
            "input": {"subagent_type": "worker", "model": "cheap", "description": "Read the code"},
        }
    ]
    assert "worker on cheap" in activity(event)
    assert event_from_line("not-json") == {}
    assert event_from_line("[]") == {}


def test_legacy_preflight_skips_unsupported_codex_without_charging(manifest):
    client = FakeGateway()
    result = preflight(manifest, client)
    assert not result.blocked
    assert "codex" in result.skipped_harnesses
    assert set(client.probes) == {("claude", m) for m in client.routes}
    assert result.prices == PRICES
    assert result.document()["recipe_inventory"]["claude"]["is_supported"] is True


@pytest.mark.parametrize(
    "defect",
    [
        "main_missing",
        "main_unpriced",
        "main_uncallable",
        "default_missing",
        "validation",
        "validation_unavailable",
        "not_ready",
    ],
)
def test_preflight_required_failures_cannot_be_waived(manifest, defect):
    client = FakeGateway()
    if defect == "main_missing":
        client.listed.remove(client.main)
    elif defect == "main_unpriced":
        del client.rates["main"]
    elif defect == "main_uncallable":
        client.probe_errors[client.main] = "denied"
    elif defect == "default_missing":
        client.defaults.append("system.ai.absent")
    elif defect == "validation":
        client.validation = {"is_supported": False}
    elif defect == "validation_unavailable":
        client.validation_error = "HTTP 404"
    else:
        client.ready = False
    assert preflight(manifest, client, skip_missing=True).blocked


@pytest.mark.parametrize(
    "defect", ["route_unpriced", "route_missing", "route_uncallable", "expected_missing"]
)
def test_preflight_optional_failures_require_explicit_waiver(manifest, defect):
    client = FakeGateway()
    if defect == "route_unpriced":
        del client.rates["cheap"]
    elif defect == "route_missing":
        client.listed.remove("system.ai.cheap")
    elif defect == "route_uncallable":
        client.probe_errors["system.ai.cheap"] = "denied"
    else:
        manifest = replace(
            manifest, expected_route_models={"claude": ["system.ai.absent"], "codex": []}
        )
    assert preflight(manifest, client).blocked
    waived = preflight(manifest, client, skip_missing=True)
    assert not waived.blocked
    assert waived.skipped_models
    assert all(row["hint"] for row in waived.checks if not row["ok"])


def test_model_key_matches_provider_spellings():
    assert model_key("anthropic.claude-haiku-4-5-20251001-v1:0") == "claude-haiku-4-5"


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_accounting_on_saved_stream_fixtures(harness):
    accounting = StreamAccounting(PRICES, harness, "system.ai.main")
    for line in (FIXTURE / f"{harness}-stream.jsonl").read_text().splitlines():
        accounting.add(event_from_line(line))
    summary = accounting.summary()
    assert summary["known_cost_usd"] > 0
    assert summary["partial"] is (harness == "codex")
    if harness == "claude":
        assert summary["tokens"] == 290
        assert summary["harness_reference_cost_usd"] == 999


def test_later_usage_resolves_cache_ttl_without_losing_unknown_classes():
    accounting = StreamAccounting(PRICES)
    accounting.add(
        message("same", input_tokens=10, mystery_tokens=8, cache_creation_input_tokens=20)
    )
    accounting.add(
        message(
            "same",
            input_tokens=10,
            mystery_tokens=2,
            cache_creation_input_tokens=20,
            cache_creation={"ephemeral_1h_input_tokens": 20},
        )
    )
    accounting.add(result_event(message("same", input_tokens=10, cache_creation_input_tokens=20)))
    unpriced = accounting.summary()["unpriced"]
    assert unpriced == [{"model": "main", "token_class": "mystery_tokens", "tokens": 8}]
    assert accounting.summary()["models"]["main"]["tokens"]["cache_write_1h"] == 20


def test_preflight_unexpected_gateway_failure_has_a_fix_hint(manifest):
    class BrokenGateway(FakeGateway):
        def inventory(self, harness, model):
            raise RuntimeError("credentials expired")

    result = preflight(manifest, BrokenGateway())
    assert result.blocked
    assert all(row["hint"] for row in result.checks if not row["ok"])


def test_preflight_probe_and_validation_exceptions_are_reported(manifest):
    class BrokenGateway(FakeGateway):
        def probe(self, harness, model):
            raise OSError("connection unavailable")

        def validate(self, harness, models):
            raise RuntimeError("router unavailable")

    result = preflight(manifest, BrokenGateway())
    assert result.blocked
    failed = [row["check"] for row in result.checks if not row["ok"]]
    assert "routes:validate" in failed
    assert any(name.startswith("callable:") for name in failed)


def test_git_source_requires_partial_clone_before_fetching_blobs(fixture_copy, tmp_path):
    git(fixture_copy, "init", "--quiet")
    git(fixture_copy, "add", "--all")
    git(
        fixture_copy,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        "Fixture",
    )
    with pytest.raises(ValueError, match="partial clone"):
        DemoSource.open(tmp_path / "checkout", fixture_copy.as_uri())
    assert not (tmp_path / "checkout" / "project").exists()
