"""Exercise demo delegation and the recipe contract at synthetic service boundaries."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
from rich.console import Console
from typer.testing import CliRunner

from tests.smart_router_demo_helpers import FIXTURE, PRICES, FakeGateway
from ucode.smart_routing.demo import cli, delegation
from ucode.smart_routing.demo.accounting import StreamAccounting, transcript_lines
from ucode.smart_routing.demo.content import DemoSource, load_manifest
from ucode.smart_routing.demo.doctor import diagnose
from ucode.smart_routing.demo.preflight import preflight
from ucode.smart_routing.demo.report import print_results
from ucode.smart_routing.demo.runner import DemoRunner

MAIN = "system.ai.main"
OTHER = "system.ai.off-family"


class RecipeGateway(FakeGateway):
    def __init__(self):
        super().__init__()
        self.routes = [MAIN]
        self.rates["off-family"] = PRICES["cheap"]

    def system_models(self):
        return [MAIN, *(f"system.ai.unrelated-{i}" for i in range(53)), OTHER, "outside.ai.alias"]

    def validate(self, harness, models):
        if len(models) > 50:
            return {}, "Too many options"
        return {
            "is_supported": {MAIN, OTHER}.issubset(models),
            "eligible_route_options": [
                {"harness": harness, "model": m} for m in models if m in (MAIN, OTHER)
            ]
            + [{"harness": "foreign", "model": "system.ai.unrelated-1"}],
        }, None

    def select_worker(self, harness, task, models):
        if OTHER not in models:
            raise RuntimeError("No cross-family selection available.")
        return SimpleNamespace(model=OTHER, rationale="<synthetic choice>")


@pytest.fixture
def manifest():
    return replace(
        load_manifest(FIXTURE),
        controlled_delegation=True,
        main_models={"claude": MAIN, "codex": MAIN},
    )


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_pool_spans_batches_and_agent_picker_without_probing_unrelated_models(manifest, agent):
    gateway = RecipeGateway()
    result = preflight(manifest, gateway, harnesses=(agent,))
    assert not result.blocked
    assert set(result.pools[agent]) == {MAIN, OTHER}
    assert set(gateway.probes) == {(agent, MAIN), (agent, OTHER)}


@pytest.mark.parametrize(
    "failure", ["HTTP 400: responses API is not enabled for model", "HTTP 403: denied"]
)
def test_probe_exclusions_cannot_bypass_recipe_minimum(manifest, failure):
    gateway = RecipeGateway()
    gateway.probe_errors[OTHER] = failure
    result = preflight(manifest, gateway, harnesses=("codex",), skip_missing=True)
    assert result.blocked
    assert OTHER not in result.pools["codex"]


def test_unpriced_worker_blocks_before_inference(manifest):
    gateway = RecipeGateway()
    del gateway.rates["off-family"]
    assert preflight(manifest, gateway, harnesses=("claude",)).blocked
    assert not gateway.probes


def test_doctor_uses_gateway_verdict_and_scopes_alternatives_to_installed_agent():
    gateway = FakeGateway()
    gateway.prepare_workspace()
    gateway.validation.update(
        is_supported=False,
        available_route_options=[
            {"harness": "codex", "model": OTHER},
            {"harness": "claude_code", "model": "system.ai.foreign"},
        ],
    )
    result = diagnose(gateway, ("codex",))
    assert result["blocked"]
    assert result["agents"]["codex"]["alternatives"] == [OTHER]
    gateway.validation["is_supported"] = True
    assert not diagnose(gateway, ("codex",))["blocked"]
    assert not gateway.probes


def test_native_worker_and_main_review_accounted_and_presented(tmp_path, manifest, monkeypatch):
    class BusyGateway(RecipeGateway):
        busy = True

        def select_worker(self, harness, task, models):
            if self.busy:
                self.busy = False
                raise RuntimeError("router returned HTTP 429")
            return super().select_worker(harness, task, models)

    gateway = BusyGateway()
    checks = preflight(manifest, gateway, harnesses=("codex",))
    monkeypatch.setattr(delegation, "executable", lambda name: name)
    usage = {
        "input_tokens": 100,
        "cached_input_tokens": 20,
        "cache_write_input_tokens": 10,
        "reasoning_output_tokens": 4,
        "output_tokens": 6,
    }
    event = json.dumps({"type": "turn.completed", "usage": usage})

    def launch(argv, **kwargs):
        model = argv[argv.index("--model") + 1]
        script = f"""
from pathlib import Path
import sys
prompt=sys.stdin.read()
if 'reviewing' in prompt:
    assert {model!r}=={MAIN!r}
    assert '42' in Path('answer.py').read_text()
else:
    Path('answer.py').write_text('def answer(): return 42\\n')
print({event!r})
"""
        return subprocess.Popen([sys.executable, "-I", "-c", script], **kwargs)

    runner = DemoRunner(
        tmp_path / "run",
        DemoSource(FIXTURE, None, False),
        manifest,
        [manifest.tasks[0]],
        checks,
        harness="codex",
        gateway=gateway,
        launcher=launch,
    )
    report = runner.run()
    assert report["comparison_valid"]
    assert all(r["passed"] for r in report["sessions"])
    assert report["arms"]["on"]["tokens"] == 212
    assert set(report["arms"]["on"]["models"]) == {"main", "off-family"}
    assert report["delta_usd"] < 0
    page = (runner.directory / "report.html").read_text()
    assert "off-family" in page and "&lt;synthetic choice&gt;" in page
    assert "workspace.invalid" not in page
    assert OTHER in (runner.directory / "report.md").read_text()
    console = Console(record=True, width=100)
    print_results(report, console)
    assert "off-family" in console.export_text()


@pytest.mark.parametrize(
    "model,suffix,partial",
    [
        ("glm-5-3-flash", "-on-sp-v1", False),
        ("kimi-k3-1-pro", "-highspeed-on-sp-v1", False),
        ("claude-example", "", True),
    ],
)
def test_pinned_messages_adapter_single_write_tariff_and_deployment_suffix(model, suffix, partial):
    price = replace(PRICES["cheap"], cache_write_1h=None)
    accounting = StreamAccounting(
        {model: price},
        main_model="system.ai." + model,
        pinned_worker=True,
        response_aliases={model + suffix: "system.ai." + model} if suffix else {},
    )
    accounting.add(
        {
            "type": "assistant",
            "message": {
                "id": "m",
                "model": model + suffix,
                "usage": {"input_tokens": 20, "output_tokens": 3, "cache_creation_input_tokens": 8},
            },
        }
    )
    accounting.add(
        {
            "type": "result",
            "subtype": "success",
            "modelUsage": {
                model: {
                    "inputTokens": 20,
                    "outputTokens": 3,
                    "thinkingTokens": 1,
                    "cacheReadInputTokens": 0,
                    "cacheCreationInputTokens": 8,
                }
            },
        }
    )
    result = accounting.summary()
    assert result["partial"] is partial
    assert set(result["models"]) == {model}


def test_watch_omits_reasoning_items():
    assert not transcript_lines({"item": {"type": "reasoning", "text": "private"}})


@pytest.mark.parametrize("flags, agent", [([], "Claude Code"), (["--codex"], "Codex")])
def test_declining_demo_after_preview_preserves_budget_and_task_choice(
    monkeypatch, manifest, flags, agent
):
    gateway = RecipeGateway()
    monkeypatch.setattr("ucode.smart_routing.demo.preflight.WorkspaceGateway", lambda: gateway)
    monkeypatch.setattr(cli, "sys", SimpleNamespace(stdin=SimpleNamespace(isatty=lambda: True)))
    monkeypatch.setattr(cli, "_open_source", lambda *a, **kw: DemoSource(FIXTURE, None, False))
    monkeypatch.setattr("ucode.smart_routing.demo.content.load_manifest", lambda root: manifest)
    result = CliRunner().invoke(
        cli.app,
        ["demo", *flags, "--tasks", "trace", "--max-cost-per-arm", "1.75", "--model", OTHER],
        input="n\n",
    )
    assert result.exit_code == 0, result.output
    assert agent in result.output and "off-family" in result.output
    assert "$1.75" in result.output
    assert manifest.tasks[1].title in result.output and manifest.tasks[0].title not in result.output
    assert not gateway.probes


@pytest.mark.parametrize(
    "tty,flags,expected",
    [
        (True, [], True),
        (True, ["--no-open"], False),
        (True, ["--json"], False),
        (False, [], False),
        (False, ["--open"], True),
        (False, ["--json", "--open"], True),
    ],
)
def test_demo_browser_choice(tmp_path, monkeypatch, manifest, tty, flags, expected):
    import typer

    monkeypatch.setattr(cli, "sys", SimpleNamespace(stdin=SimpleNamespace(isatty=lambda: tty)))
    monkeypatch.setattr(cli, "demo_root", lambda: tmp_path)
    monkeypatch.setattr("ucode.smart_routing.demo.preflight.WorkspaceGateway", RecipeGateway)
    monkeypatch.setattr(cli, "_open_source", lambda *a, **kw: DemoSource(FIXTURE, None, False))
    monkeypatch.setattr("ucode.smart_routing.demo.content.load_manifest", lambda root: manifest)

    def check_browser(self):
        assert self.open_browser is expected
        raise typer.Exit(0)

    monkeypatch.setattr(DemoRunner, "run", check_browser)
    result = CliRunner().invoke(cli.app, ["demo", "--yes", *flags])
    assert result.exit_code == 0, result.output
