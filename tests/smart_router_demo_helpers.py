"""Synthetic agent and gateway fixtures shared by Smart Router component tests."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from ucode.smart_routing.demo.content import DemoSource, load_manifest
from ucode.smart_routing.demo.preflight import HarnessInventory, preflight
from ucode.smart_routing.demo.runner import DemoRunner
from ucode.smart_routing.pricing import ModelPrice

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


def fake_launcher(processes, flags=(), *, barrier=None):
    def launch(argv, **kwargs):
        command = [sys.executable, "-I", str(FIXTURE / "fake_agent.py"), *flags]
        if barrier:
            command += ["--barrier", str(barrier)]
        proc = subprocess.Popen(command, **kwargs)
        processes.append(proc)
        return proc

    return launch


def build_runner(tmp_path, *, flags=(), cap=5, timeout=None, source=None, barrier=None):
    manifest = load_manifest(FIXTURE)
    task = manifest.tasks[0]
    if timeout:
        task = replace(task, timeout_seconds=timeout)
    checks = preflight(manifest, FakeGateway(), harnesses=("claude",))
    processes = []
    runner = DemoRunner(
        tmp_path / "run",
        source or DemoSource(FIXTURE, None, False),
        manifest,
        [task],
        checks,
        launcher=fake_launcher(processes, flags, barrier=barrier),
        max_cost_per_arm=cap,
    )
    return runner, processes


def _session(arm, cost, *, partial=False):
    return {
        "arm": arm,
        "task": "fix",
        "status": "completed",
        "passed": True,
        "routing": {
            "enabled_proven": arm == "on",
            "state": "enabled_no_decisions" if arm == "on" else "off",
            "decision_count": 0,
        },
        "started_at": 10,
        "finished_at": 12,
        "elapsed_seconds": 2,
        "verification": {"passed": True, "checks": [{"name": "test", "ok": True, "detail": "ok"}]},
        "accounting": {
            "cost_usd": None if partial else cost,
            "known_cost_usd": cost,
            "tokens": 10,
            "models": {"main": {"known_cost_usd": cost, "tokens": {"input": 10}}},
            "partial": partial,
            "warnings": ["partial capture"] if partial else [],
            "unpriced": [],
        },
    }
