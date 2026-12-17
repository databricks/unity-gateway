"""Real subprocess/component checks with fake agents and no workspace requests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tests.test_smart_router_demo import FIXTURE, FakeGateway
from ucode.smart_routing.demo import cli as demo_cli
from ucode.smart_routing.demo import content
from ucode.smart_routing.demo.content import DemoSource, git, load_manifest
from ucode.smart_routing.demo.preflight import preflight
from ucode.smart_routing.demo.presentation import make_report, render_report
from ucode.smart_routing.demo.runner import DemoRunner, verify


@pytest.fixture(autouse=True)
def fixture_development_content(monkeypatch, tmp_path):
    monkeypatch.setattr(demo_cli, "demo_root", lambda: tmp_path / "demo")
    monkeypatch.setattr(content, "development_source", lambda: FIXTURE)


def fake_launcher(processes, flags=(), *, barrier=None):
    def launch(argv, **kwargs):
        assert argv[:3] == [sys.executable, "-m", "ucode.entrypoint"]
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


def test_runner_real_subprocesses_parallel_and_deferred_verification(tmp_path):
    processes = []

    class GuardedSource(DemoSource):
        fetched = False

        def fetch_verifiers(self):
            assert len(processes) == 2
            assert all(proc.poll() is not None for proc in processes)
            self.fetched = True
            super().fetch_verifiers()

    source = GuardedSource(FIXTURE, None, False)
    runner, _ = build_runner(tmp_path, source=source)
    runner.launcher = fake_launcher(processes, barrier=tmp_path / "barrier")
    report = runner.run()
    assert source.fetched
    assert report["arms"]["off"]["tasks_passed"] == 1
    assert report["arms"]["on"]["tasks_passed"] == 1
    assert report["arms"]["on"]["tests_passed"] == 1
    assert report["delta_usd"] < 0
    assert report["delta_pct"] < 0
    assert all(proc.poll() is not None for proc in processes)
    for arm in ("off", "on"):
        root = runner.directory / "arms" / arm / "fix"
        assert (root / "stream.jsonl").read_text()
        assert json.loads((root / "verify.json").read_text())["passed"]
        assert "return 42" in (root / "workdir" / "answer.py").read_text()
        assert "answer.py" in git(root / "workdir", "diff", "--name-only")
        assert not (root / "workdir" / "verifiers").exists()
        assert not (root / "workdir" / "solutions").exists()
    assert "return 1" in (runner.directory / "original" / "fix" / "answer.py").read_text()
    assert "return 0" in (runner.directory / "pristine" / "answer.py").read_text()
    assert json.loads((runner.directory / "report.json").read_text())["run_id"] == "run"
    assert "Smart Routing OFF" in (runner.directory / "report.md").read_text()


@pytest.mark.parametrize(
    "flags,cap,timeout,expected",
    [
        (("--silent",), 5, 1, "timeout"),
        (("--expensive",), 0.001, None, "cost_cap"),
        (("--unpriced",), 5, None, "unpriced_usage"),
    ],
)
def test_runner_limits_stop_sessions_and_write_honest_report(
    tmp_path, flags, cap, timeout, expected
):
    runner, processes = build_runner(tmp_path, flags=flags, cap=cap, timeout=timeout)
    report = runner.run()
    assert all(row["status"] == expected for row in report["sessions"])
    assert all(not row["passed"] for row in report["sessions"])
    assert all(proc.poll() is not None for proc in processes)
    assert (runner.directory / "report.json").is_file()
    if expected != "cost_cap":
        assert report["delta_usd"] is None
    if expected == "unpriced_usage":
        assert report["arms"]["on"]["unpriced"]


def test_runner_cancelled_before_start_still_has_partial_report(tmp_path):
    runner, processes = build_runner(tmp_path)
    runner.cancelled.set()
    report = runner.run()
    assert not processes
    assert all(row["status"] == "interrupted" for row in report["sessions"])
    assert report["delta_usd"] is None


def test_runner_handles_launch_failure_and_still_verifies(tmp_path):
    runner, _ = build_runner(tmp_path)

    def unavailable(*args, **kwargs):
        raise OSError("agent executable unavailable")

    runner.launcher = unavailable
    report = runner.run()
    assert all(row["status"] == "error" for row in report["sessions"])
    assert report["arms"]["on"]["tasks_passed"] == 0
    assert report["delta_usd"] is None


def test_runner_blocks_before_launch_on_failed_preflight(tmp_path):
    runner, processes = build_runner(tmp_path)
    runner.preflight.checks.append({"ok": False, "blocking": True})
    with pytest.raises(ValueError, match="Preflight"):
        runner.run()
    assert not processes


def test_verifier_contract_refuses_disagreement(tmp_path):
    root = tmp_path / "content"
    verifier = root / "verifiers" / "fix" / "verify.py"
    verifier.parent.mkdir(parents=True)
    verifier.write_text(
        'import json\nprint(json.dumps({"task":"fix","passed":True,"checks":[{"name":"bad","ok":False,"detail":"failed"}]}))\n'
    )
    work = tmp_path / "workdir"
    work.mkdir()
    result = verify(
        DemoSource(root, None, False), load_manifest(FIXTURE).tasks[0], work, work, dict(os.environ)
    )
    assert result["passed"] is False
    assert "disagree" in result["checks"][0]["detail"]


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


def test_report_honestly_shows_cost_increase_and_model_shares():
    report = make_report("run", "claude", [_session("off", 1), _session("on", 1.25)], {}, {})
    assert report["delta_usd"] == 0.25
    assert report["delta_pct"] == 25
    rendered = render_report(report)
    assert "increase" in rendered and "+25.00%" in rendered
    assert "100.0%" in rendered and "1/1" in rendered
    partial = make_report(
        "run", "codex", [_session("off", 1), _session("on", 0.2, partial=True)], {}, {}
    )
    assert partial["delta_usd"] is None
    assert not partial["comparison_valid"] and partial["routing_valid"]
    assert not partial["accounting_complete"]
    assert "no savings claimed" in render_report(partial)


def test_report_zero_baseline_has_no_fabricated_percentage():
    report = make_report("run", "claude", [_session("off", 0), _session("on", 1)], {}, {})
    assert report["delta_usd"] == 1
    assert report["delta_pct"] is None
    assert "undefined" in render_report(report)


def test_cli_registered_on_ug_root_without_network():
    from ucode.cli import app

    runner = CliRunner()
    help_result = runner.invoke(app, ["smart-router", "demo", "--help"])
    assert help_result.exit_code == 0
    for command in ("preflight", "tasks", "watch", "report"):
        assert command in help_result.stdout
    result = runner.invoke(app, ["smart-router", "demo", "tasks", "--json"])
    assert result.exit_code == 0, result.output
    assert [row["id"] for row in json.loads(result.stdout)] == ["fix", "trace"]


def test_cli_default_is_actionable_after_workspace_step(monkeypatch):
    monkeypatch.setattr("ucode.smart_routing.demo.preflight.WorkspaceGateway", FakeGateway)
    monkeypatch.setattr(content, "development_source", lambda: None)
    monkeypatch.setattr(content, "installed_version", lambda: "unknown")
    result = CliRunner().invoke(demo_cli.app, ["demo", "--json"])
    assert result.exit_code == 1
    assert "unreleased" in json.loads(result.stdout)["error"]


def test_cli_requires_cost_confirmation_before_model_access(monkeypatch):
    monkeypatch.setattr("ucode.smart_routing.demo.preflight.WorkspaceGateway", FakeGateway)
    result = CliRunner().invoke(demo_cli.app, ["demo", "--json"])
    assert result.exit_code == 1
    assert "--yes" in json.loads(result.stdout)["error"]


def test_preflight_checks_only_selected_agent(monkeypatch):
    gateway = FakeGateway()
    monkeypatch.setattr(
        "ucode.smart_routing.demo.preflight.WorkspaceGateway", lambda **kwargs: gateway
    )
    result = CliRunner().invoke(demo_cli.app, ["demo", "preflight", "--json"])
    assert result.exit_code == 0, result.output
    assert not json.loads(result.stdout)["blocked"]
    assert gateway.harnesses == ["claude"]


def test_cli_saved_report_and_readable_watch(tmp_path, monkeypatch):
    monkeypatch.setattr(demo_cli, "APP_DIR", tmp_path)
    directory = demo_cli.demo_root() / "run"
    session = directory / "arms" / "on" / "fix"
    session.mkdir(parents=True)
    report = make_report("run", "claude", [_session("off", 1), _session("on", 0.5)], {}, {})
    (directory / "run.json").write_text(json.dumps({"tasks": ["fix"], "status": "finished"}))
    (directory / "report.json").write_text(json.dumps(report))
    event = {
        "type": "assistant",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "name": "Agent",
                    "input": {"subagent_type": "worker", "model": "cheap", "description": "fix"},
                }
            ]
        },
    }
    (session / "stream.jsonl").write_text(json.dumps(event) + "\n")
    (session / "routing.jsonl").write_text(
        json.dumps({"type": "decision", "selected_model": "cheap", "rationale": "small task"})
        + "\n"
    )
    result = CliRunner().invoke(demo_cli.app, ["demo", "report", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["delta_usd"] == -0.5
    watched = CliRunner().invoke(
        demo_cli.app, ["demo", "watch", "run", "--arm", "on", "--task", "fix"]
    )
    assert watched.exit_code == 0, watched.output
    assert "worker on cheap" in watched.stdout and "small task" in watched.stdout
    invalid = CliRunner().invoke(demo_cli.app, ["demo", "report", "../escape"])
    assert invalid.exit_code == 1


@pytest.mark.skipif(
    sys.platform == "win32", reason="os.kill(SIGINT) terminates the process on Windows"
)
def test_actual_sigint_reaps_agents_and_writes_partial_report(tmp_path):
    """A separate driver keeps pytest's own interrupt handling out of this regression."""
    code = """
import os, signal, subprocess, sys, threading
from pathlib import Path
from tests.test_smart_router_demo_runner import build_runner, fake_launcher
root = Path(sys.argv[1])
runner, processes = build_runner(root, flags=("--silent",))
launch = runner.launcher
lock = threading.Lock()
def interrupting_launch(*args, **kwargs):
    with lock:
        proc = launch(*args, **kwargs)
        if len(processes) == 2:
            timer = threading.Timer(0.2, lambda: os.kill(os.getpid(), signal.SIGINT))
            timer.start()
        return proc
runner.launcher = interrupting_launch
report = runner.run()
assert all(proc.poll() is not None for proc in processes)
assert all(row["status"] == "interrupted" for row in report["sessions"])
"""
    # This isolated test process imports the checkout explicitly, not the external content repo.
    root = Path(__file__).parents[1]
    completed = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert (tmp_path / "run" / "report.json").is_file()


@pytest.mark.parametrize("mismatch", [False, True])
def test_runner_crosschecks_on_arm_against_real_savings_pricer(tmp_path, monkeypatch, mismatch):
    from ucode.smart_routing import savings
    from ucode.smart_routing.demo import runner as runner_module

    monkeypatch.setattr(runner_module, "APP_DIR", tmp_path / "app")
    runner, _ = build_runner(tmp_path)
    snapshot = (
        savings.usage_directory(tmp_path / "app", "https://workspace.invalid")
        / "fixture-on-fix.json"
    )
    snapshot.parent.mkdir(parents=True)
    usage = {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_input_tokens": 10,
        "cache_creation_input_tokens": 15,
        "cache_creation": {"ephemeral_5m_input_tokens": 5, "ephemeral_1h_input_tokens": 10},
    }
    entries = [
        {
            "agent": agent,
            "served": model,
            "baseline": "system.ai.main",
            "routed": agent != "main",
            "usage": usage,
        }
        for agent, model in [("main", "system.ai.main"), ("child", "system.ai.cheap")]
    ]
    if mismatch:
        entries.pop()
    snapshot.write_text(
        json.dumps({"version": 2, "start_model": "system.ai.main", "entries": entries})
    )
    report = runner.run()
    on = next(row for row in report["sessions"] if row["arm"] == "on")
    assert on["savings_crosscheck"]["available"]
    assert on["savings_crosscheck"]["matches"] is not mismatch
    assert (report["delta_usd"] is None) is mismatch


def test_runner_checks_unpatched_project_not_the_injected_bug(tmp_path):
    source = tmp_path / "source"
    import shutil

    shutil.copytree(FIXTURE, source)
    manifest_path = source / "manifest.toml"
    manifest_path.write_text(
        manifest_path.read_text().replace(
            'project_check = ["{python}", "-I", "-m", "compileall", "-q", "."]',
            'project_check = ["{python}", "-I", "-c", "from pathlib import Path; assert \'return 0\' in Path(\'answer.py\').read_text()"]',
        )
    )
    manifest = load_manifest(source)
    checks = preflight(manifest, FakeGateway(), harnesses=("claude",))
    processes = []
    report = DemoRunner(
        tmp_path / "run",
        DemoSource(source, None, False),
        manifest,
        manifest.select(),
        checks,
        launcher=fake_launcher(processes),
    ).run()
    assert all(row["passed"] for row in report["sessions"])


def test_startup_is_serialized_until_init_but_execution_overlaps(tmp_path):
    markers = tmp_path / "startup"
    runner, processes = build_runner(
        tmp_path,
        flags=("--startup-delay", "--startup-markers", str(markers)),
        barrier=tmp_path / "barrier",
    )
    launch = runner.launcher

    def guarded(argv, **kwargs):
        if processes:
            assert any(markers.iterdir()), "Second launch started before the first native init."
        return launch(argv, **kwargs)

    runner.launcher = guarded
    report = runner.run()
    assert all(row["passed"] for row in report["sessions"])
    first, second = sorted(report["sessions"], key=lambda row: row["started_at"])
    assert first["startup_completed_at"] <= second["started_at"]
    assert second["started_at"] < first["finished_at"]


def test_doctor_reports_both_agents_without_content(monkeypatch):
    monkeypatch.setattr(
        content,
        "development_source",
        lambda: (_ for _ in ()).throw(AssertionError("doctor must not resolve content")),
    )
    monkeypatch.setattr("ucode.smart_routing.demo.preflight.WorkspaceGateway", FakeGateway)
    result = CliRunner().invoke(demo_cli.app, ["doctor", "--all-harnesses", "--json"])
    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert set(document["agents"]) == {"claude", "codex"}
    assert all(a["ready"] for a in document["agents"].values())


def test_yes_never_authorizes_source_reconfiguration(monkeypatch):
    from ucode.smart_routing.demo.configuration import SourceConfiguration

    calls = []

    class CustomGateway(FakeGateway):
        def source(self, harness, model=None):
            return SourceConfiguration(
                harness,
                "custom provider",
                False,
                ["ug", "configure", "--agent", harness, "--model-location", "system.ai"],
            )

        def reconfigure(self, harness):
            calls.append(harness)

    monkeypatch.setattr("ucode.smart_routing.demo.preflight.WorkspaceGateway", CustomGateway)
    result = CliRunner().invoke(demo_cli.app, ["demo", "--yes", "--json"])
    assert result.exit_code == 1, result.output
    assert "ug configure" in json.loads(result.stdout)["error"]
    assert not calls


def test_removed_repository_options_are_not_accepted():
    runner = CliRunner()
    help_result = runner.invoke(demo_cli.app, ["demo", "--help"])
    assert "--demo-repo" not in help_result.stdout
    assert "--ref" not in help_result.stdout
    for option in ("--demo-repo", "--ref"):
        result = runner.invoke(demo_cli.app, ["demo", option, "anything"])
        assert result.exit_code != 0


def test_unexpected_session_failure_cancels_sibling_and_stops_watch(monkeypatch):
    import threading

    runner, _ = build_runner(demo_cli.demo_root())
    started = threading.Event()
    stopped = threading.Event()

    def session(arm, task):
        if arm == "off":
            assert started.wait(5)
            raise LookupError("worker failed")
        started.set()
        if runner.cancelled.wait(5):
            stopped.set()

    monkeypatch.setattr(runner, "_session", session)
    with pytest.raises(RuntimeError) as failure:
        runner.run()
    assert isinstance(failure.value.__cause__, LookupError)
    assert stopped.is_set()
    assert json.loads((runner.directory / "run.json").read_text())["status"] == "failed"
    assert not (runner.directory / "report.json").exists()
    from types import SimpleNamespace

    monkeypatch.setattr(
        demo_cli,
        "time",
        SimpleNamespace(sleep=lambda delay: pytest.fail("watch waited for a failed run")),
    )
    result = CliRunner().invoke(demo_cli.app, ["demo", "watch", "run"])
    assert result.exit_code == 1 and "failed" in result.output.lower()


def test_root_help_and_router_hooks_defer_entire_demo_package():
    # Use a fresh interpreter because this test module already imports the demo.
    script = """
import sys
from typer.testing import CliRunner
from ucode.cli import app

runner = CliRunner()
for command in ([], ["claude-router-hook"], ["codex-router-hook"]):
    result = runner.invoke(app, [*command, "--help"])
    assert result.exit_code == 0, result.output
    if not command:
        assert "smart-router" in result.output
    assert "ucode.smart_routing.demo" not in sys.modules, command
result = runner.invoke(app, ["smart-router", "--help"])
assert result.exit_code == 0, result.output
assert "doctor" in result.output and "demo" in result.output
"""
    check = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30
    )
    assert check.returncode == 0, check.stdout + check.stderr


@pytest.mark.skipif(os.name == "nt", reason="POSIX process group signals")
def test_stop_does_not_escalate_after_process_group_disappears(monkeypatch):
    import signal
    from unittest.mock import Mock

    from ucode.smart_routing.demo.runner import stop_process_tree

    def signal_group(pid, sig):
        if sig == signal.SIGKILL:
            pytest.fail("An already absent process group must not receive SIGKILL")
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", signal_group)
    stop_process_tree(Mock(pid=1234, returncode=0))


@pytest.mark.skipif(os.name == "nt", reason="POSIX process group signals")
@pytest.mark.parametrize("returncode", [0, None])
def test_group_permission_error_requires_exited_leader(monkeypatch, returncode):
    import signal
    from unittest.mock import Mock

    from ucode.smart_routing.demo.runner import stop_process_tree

    def signal_group(pid, sig):
        if sig == signal.SIGTERM:
            raise PermissionError
        if sig == 0:
            raise ProcessLookupError
        pytest.fail("No descendants remain")

    monkeypatch.setattr(os, "killpg", signal_group)
    proc = Mock(pid=1234)
    proc.poll.return_value = returncode
    if returncode is None:
        with pytest.raises(PermissionError):
            stop_process_tree(proc)
    else:
        stop_process_tree(proc)
