"""Bounded regression checks for runtime proof, honest UNKNOWNs and probe consent."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from tests.test_smart_router_demo import FIXTURE, PRICES, FakeGateway, message, result_event
from tests.test_smart_router_demo_runner import _session, build_runner
from ucode.agents import claude
from ucode.smart_routing.demo import cli as demo_cli
from ucode.smart_routing.demo.accounting import StreamAccounting
from ucode.smart_routing.demo.configuration import on_routing_readiness
from ucode.smart_routing.demo.content import load_manifest
from ucode.smart_routing.demo.preflight import preflight
from ucode.smart_routing.demo.presentation import Dashboard, make_report, render_report


@pytest.mark.parametrize(
    "settings",
    [
        {"disableAllHooks": True},
        {"allowManagedHooksOnly": True},
        {"env": {"ENABLE_SMART_ROUTING_V2": "0", "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0"}},
    ],
)
def test_on_policy_lockdown_blocks_before_auth_or_billable_probes(tmp_path, monkeypatch, settings):
    managed = tmp_path / "managed-settings.json"
    managed.write_text(json.dumps(settings))
    private = tmp_path / "ucode-settings.json"
    private.write_text("{}")
    user = tmp_path / "user.json"
    user.write_text("{}")
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", private)
    monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", user)
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    class Client(FakeGateway):
        def routing_ready(self, harness):
            return on_routing_readiness(tmp_path)

        def inventory(self, *args):
            raise AssertionError("Policy must block before authentication/inventory.")

    client = Client()
    result = preflight(load_manifest(FIXTURE), client, harnesses=("claude",))
    assert result.blocked and not client.probes
    assert any(
        row["check"] == "ON routing/hook policy" and row["ok"] is False for row in result.checks
    )


def test_loaded_plugin_validation_and_empty_overrides_do_not_prove_hooks_ran(tmp_path):
    runner, _ = build_runner(tmp_path, flags=("--loaded-only",))
    report = runner.run()
    on = next(row for row in report["sessions"] if row["arm"] == "on")
    assert on["routing"]["init_agents_verified"] and on["routing"]["validation_accepted"]
    assert not on["routing"]["runtime_receipts"] and not on["routing"]["enabled_proven"]
    assert not report["comparison_valid"] and report["delta_usd"] is None
    assert "Comparison INVALID" in render_report(report)


def test_no_hook_receipt_and_zero_spawns_is_not_exercised_without_savings(tmp_path):
    runner, _ = build_runner(tmp_path, flags=("--loaded-only", "--no-spawns"))
    report = runner.run()
    on = next(row for row in report["sessions"] if row["arm"] == "on")
    assert on["status"] == "completed"
    assert on["routing"]["state"] == "enabled_not_exercised" and on["routing"]["spawn_count"] == 0
    assert not report["comparison_valid"] and report["delta_usd"] is None
    assert "routing enabled but not exercised: no subagent spawns" in render_report(report)


def _complete_child_events():
    root = message("root", input_tokens=10, output_tokens=5)
    root["message"]["content"] = [{"type": "tool_use", "id": "spawn", "name": "Agent"}]
    child = message("child", "system.ai.cheap", parent="spawn", input_tokens=20, output_tokens=5)
    completed = {
        "type": "user",
        "message": {
            "content": [{"type": "tool_result", "tool_use_id": "spawn", "content": "done"}]
        },
    }
    return root, child, completed


def _stats(**changes):
    # Native SDKSubagentStats schema: killed is a breakdown, not a scalar.
    return {
        "spawned": 1,
        "requested": {"background": 0, "foreground": 1, "unset": 0},
        "started_in_background": 0,
        "by_type": {"worker": 1},
        "max_depth": 1,
        "spawned_by_subagents": 0,
        "completed": 1,
        "failed": 0,
        "killed": {"parent": 0, "user": 0, "system": 0},
        "refused": {"depth_limit": 0, "concurrency_limit": 0, "budget": 0},
        **changes,
    }


@pytest.mark.parametrize(
    "stats",
    [
        _stats(completed=0),
        _stats(completed=0, killed={"parent": 1, "user": 0, "system": 0}),
        _stats(completed=0, killed={"parent": 0, "user": 1, "system": 0}),
        _stats(completed=0, killed={"parent": 0, "user": 0, "system": 1}),
        _stats(stopped=1),
    ],
)
def test_terminal_subagent_stats_marks_killed_stopped_or_unfinished_children_partial(stats):
    root, child, completed = _complete_child_events()
    accounting = StreamAccounting(PRICES)
    for event in (root, child, completed, result_event(root, child, subagent_stats=stats)):
        accounting.add(event)
    summary = accounting.summary()
    assert summary["partial"] and summary["cost_usd"] is None
    assert summary["usage_crosscheck"][
        "matches"
    ]  # Incompleteness is independent of token matching.
    assert any("subagent_stats" in warning for warning in summary["warnings"])


def test_latest_completed_stats_supersede_an_earlier_running_snapshot():
    root, child, completed = _complete_child_events()
    accounting = StreamAccounting(PRICES)
    for event in (
        root,
        child,
        completed,
        result_event(root, child, subagent_stats=_stats(completed=0)),
    ):
        accounting.add(event)
    assert accounting.summary()["partial"]
    accounting.add(result_event(root, child, subagent_stats=_stats()))
    assert not accounting.summary()["partial"]


def test_spawn_without_completed_tool_result_is_partial_even_if_stats_say_completed():
    root, child, _completed = _complete_child_events()
    accounting = StreamAccounting(PRICES)
    for event in (root, child, result_event(root, child, subagent_stats=_stats())):
        accounting.add(event)
    summary = accounting.summary()
    assert summary["partial"] and summary["unfinished_tool_use_ids"] == ["spawn"]
    assert summary["cost_usd"] is None


def test_background_launch_receipt_is_not_child_completion():
    root, child, _completed = _complete_child_events()
    launched = {
        "type": "user",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "spawn",
                    "content": "Async agent launched successfully",
                }
            ]
        },
        "tool_use_result": {"status": "async_launched", "agentId": "background-agent"},
    }
    accounting = StreamAccounting(PRICES)
    for event in (root, child, launched, result_event(root, child, subagent_stats=_stats())):
        accounting.add(event)
    assert accounting.summary()["partial"]
    accounting.add(
        {
            "type": "system",
            "subtype": "task_notification",
            "task_id": "background-agent",
            "status": "completed",
        }
    )
    assert not accounting.summary()["partial"]


def test_unprobed_offered_model_is_unknown_and_needs_explicit_waiver():
    class Client(FakeGateway):
        def validate(self, harness, models):
            return {"is_supported": True}, None  # No eligibility list; don't infer callability.

    blocked = preflight(load_manifest(FIXTURE), Client(), harnesses=("claude",))
    unknown = next(row for row in blocked.checks if row["check"] == "callable: system.ai.cheap")
    assert unknown["ok"] is None and unknown["blocking"] and blocked.blocked
    waived = preflight(load_manifest(FIXTURE), Client(), harnesses=("claude",), skip_missing=True)
    unknown = next(row for row in waived.checks if row["check"] == "callable: system.ai.cheap")
    assert unknown["ok"] is None and not unknown["blocking"] and not waived.blocked


def test_unknown_status_is_never_rendered_as_pass(capsys):
    class Client(FakeGateway):
        def validate(self, harness, models):
            return {"is_supported": True}, None

    result = preflight(None, Client(), harnesses=("claude",), skip_missing=True)
    demo_cli._show_preflight(result)
    output = capsys.readouterr().err
    assert "UNKNOWN" in output


@pytest.mark.parametrize("status", ["agent_failed", "timeout", "cost_cap", "interrupted", "error"])
def test_incomplete_session_invalidates_comparison_despite_complete_tokens(status):
    off, on = _session("off", 1), _session("on", 0.5)
    off["status"] = status
    report = make_report("run", "claude", [off, on], {}, {})
    assert report["routing_valid"] and report["accounting_complete"]
    assert not report["sessions_complete"] and not report["comparison_valid"]
    assert report["delta_usd"] is None and report["delta_pct"] is None


def test_missing_arm_invalidates_comparison_and_quality_failure_does_not():
    on = _session("on", 0.5)
    assert not make_report("run", "claude", [on], {}, {})["comparison_valid"]
    off = _session("off", 1)
    on["passed"] = False
    on["verification"] = {
        "passed": False,
        "checks": [{"name": "quality", "ok": False, "detail": "regression"}],
    }
    report = make_report("run", "claude", [off, on], {}, {})
    assert report["comparison_valid"] and report["delta_usd"] == -0.5
    assert report["arms"]["on"]["tests_passed"] == 0


def test_non_usage_stream_deltas_do_not_recompute_accounting(tmp_path):
    class Counted(StreamAccounting):
        computations = 0

        def summary(self):
            self.computations += 1
            return super().summary()

    runner, _ = build_runner(tmp_path)
    accounting = Counted(PRICES)
    for _ in range(3000):
        runner._consume(
            accounting,
            "off",
            "fix",
            {
                "type": "stream_event",
                "event": {"type": "content_block_delta", "delta": {"text": "x"}},
            },
        )
    assert accounting.computations == 0
    root = message("root", input_tokens=10, output_tokens=5)
    runner._consume(accounting, "off", "fix", root)
    runner._consume(accounting, "off", "fix", result_event(root))
    assert accounting.computations == 2


def test_rich_dashboard_coalesces_refreshes_to_four_per_second():
    clock, updates = [0.0], []
    dashboard = Dashboard("run", ["fix"], machine=True, clock=lambda: clock[0])
    dashboard.live = SimpleNamespace(update=lambda table, **kwargs: updates.append(clock[0]))
    for index in range(1000):
        clock[0] = index / 1000
        dashboard.update("off", "fix", tokens=index)
    assert len(updates) <= 4
    assert dashboard.rows["off", "fix"]["tokens"] == 999


def test_plain_dashboard_prints_only_changed_nonempty_activity(capsys):
    dashboard = Dashboard("run", ["fix"], machine=True)
    dashboard.update("off", "fix", status="running")
    dashboard.update("off", "fix", tokens=10)
    dashboard.update("off", "fix", activity="Read file")
    dashboard.update("off", "fix", activity=None, tokens=20)
    dashboard.update("off", "fix", activity="")
    dashboard.update("off", "fix", activity="Read file")
    dashboard.update("off", "fix", status="completed")
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 1 and "Read file" in lines[0]


class ManyModels(FakeGateway):
    def __init__(self):
        super().__init__()
        self.routes = ["system.ai.main", *(f"system.ai.model-{index}" for index in range(25))]
        self.listed = list(self.routes)
        self.rates = {value.removeprefix("system.ai."): PRICES["main"] for value in self.routes}
        self.validation = {
            "is_supported": True,
            "eligible_route_options": [{"model": value} for value in self.routes],
        }


@pytest.mark.parametrize("approval", ["absent", "decline", "confirm", "yes"])
def test_more_than_25_probes_require_approval_before_any_model_call(approval):
    client = ManyModels()
    prompted = []

    def confirm(count):
        assert count == 26 and not client.probes
        prompted.append(count)
        return approval == "confirm"

    result = preflight(
        None,
        client,
        harnesses=("claude",),
        yes=approval == "yes",
        confirm_probes=None if approval == "absent" else confirm,
    )
    if approval in {"confirm", "yes"}:
        assert len(client.probes) == 26 and not result.blocked
    else:
        assert not client.probes and result.blocked
        assert all(
            row["ok"] is None for row in result.checks if row["check"].startswith("callable:")
        )
    assert prompted == ([26] if approval in {"decline", "confirm"} else [])


def test_doctor_yes_accepts_displayed_large_plan_without_configuring(monkeypatch):
    clients = []

    def factory():
        client = ManyModels()
        clients.append(client)
        return client

    monkeypatch.setattr(demo_cli, "WorkspaceGateway", factory)
    denied = CliRunner().invoke(demo_cli.app, ["doctor", "--json"])
    assert denied.exit_code == 1 and not clients[-1].probes
    approved = CliRunner().invoke(demo_cli.app, ["doctor", "--yes", "--json"])
    assert approved.exit_code == 0, approved.output
    assert len(clients[-1].probes) == 26
    assert "26" in approved.stderr and json.loads(approved.stdout)["billable_probes_planned"] == 26


def test_exactly_25_probes_do_not_require_extra_confirmation():
    client = ManyModels()
    client.routes.pop()
    client.listed = list(client.routes)
    client.validation = {
        "is_supported": True,
        "eligible_route_options": [{"model": value} for value in client.routes],
    }

    def forbidden(count):
        raise AssertionError("25 probes are within the unconfirmed limit.")

    result = preflight(None, client, harnesses=("claude",), confirm_probes=forbidden)
    assert not result.blocked and len(client.probes) == 25


def test_verified_native_subagent_stats_schema_fixture():
    stats = json.loads((FIXTURE / "subagent-stats.json").read_text())["subagent_stats"]
    root, child, completed = _complete_child_events()
    accounting = StreamAccounting(PRICES)
    for event in (root, child, completed, result_event(root, child, subagent_stats=stats)):
        accounting.add(event)
    assert not accounting.summary()["partial"]


def test_native_spawn_count_excludes_a_refused_tool_invocation():
    root, _child, completed = _complete_child_events()
    stats = _stats(
        spawned=0,
        completed=0,
        requested={"background": 0, "foreground": 0, "unset": 0},
        by_type={},
        refused={"depth_limit": 0, "concurrency_limit": 0, "budget": 1},
    )
    accounting = StreamAccounting(PRICES)
    for event in (root, completed, result_event(root, subagent_stats=stats)):
        accounting.add(event)
    assert accounting.spawn_count == 0 and not accounting.summary()["partial"]
