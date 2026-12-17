"""Regression coverage for routing validity, whole-tree accounting and diagnostic safety."""

from __future__ import annotations

import json
import os
import runpy
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from tests.test_smart_router_demo import FIXTURE, PRICES, FakeGateway, message, result_event
from tests.test_smart_router_demo_runner import build_runner
from ucode import cli, custom_oauth, databricks
from ucode.agents import claude
from ucode.smart_routing.demo import cli as demo_cli
from ucode.smart_routing.demo.accounting import StreamAccounting
from ucode.smart_routing.demo.capabilities import CODEX_DEMO_UNSUPPORTED
from ucode.smart_routing.demo.configuration import source_configuration
from ucode.smart_routing.demo.content import DemoSource, load_manifest
from ucode.smart_routing.demo.credentials import SIGN_IN_HINT, noninteractive_token
from ucode.smart_routing.demo.preflight import WorkspaceGateway, preflight
from ucode.smart_routing.demo.routing_evidence import RoutingEvidence
from ucode.smart_routing.demo.runner import launch_argv, verify


@pytest.mark.parametrize(
    "args",
    [
        ["exec", "--json", "-"],
        ["e", "--json", "task"],
        [
            "exec",
            "resume",
            "--last",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            "--json",
            "--enable",
            "unified_exec",
            "--",
            "task",
        ],
        ["--config", 'model="system.ai.main"', "exec", "--json", "task"],
    ],
)
def test_real_codex_predicates_disable_headless_task_shapes(args, monkeypatch):
    from ucode.smart_routing import v2

    context = SimpleNamespace(args=args, meta={cli._PROMPT_SUFFIX_KEY: tuple(args)})
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    assert not cli._has_explicit_prompt(context)
    assert not cli._smart_routing_launch_shape("codex", args, False)
    with cli._disable_smart_routing_for_subcommand("codex", context):
        assert not v2.smart_routing_enabled(None, default=False, agent="codex")
    assert os.environ["ENABLE_SMART_ROUTING_V2"] == "1"


def test_app_server_and_single_word_exec_exception_do_not_supply_routed_json_task_shape():
    assert cli._smart_routing_launch_shape("codex", ["app-server"], False)
    context = SimpleNamespace(args=["exec"], meta={cli._PROMPT_SUFFIX_KEY: ("exec",)})
    assert cli._has_explicit_prompt(context)
    assert cli._smart_routing_launch_shape("codex", ["exec"], True)
    assert not cli._smart_routing_launch_shape("codex", ["exec", "--json", "-"], False)


def test_codex_demo_fails_before_content_auth_or_launcher(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Unsupported demo must fail before any side effects.")

    client = FakeGateway()
    monkeypatch.setattr(demo_cli, "WorkspaceGateway", lambda: client)
    monkeypatch.setattr(demo_cli, "_open_source", forbidden)
    output = CliRunner().invoke(demo_cli.app, ["demo", "--codex", "--yes", "--json"])
    assert output.exit_code == 1
    assert json.loads(output.stdout)["error"] == CODEX_DEMO_UNSUPPORTED
    assert client.workspace_info["signed_in"]
    client = FakeGateway()
    result = preflight(load_manifest(FIXTURE), client, harnesses=("codex",))
    assert result.blocked and not client.harnesses and not client.probes
    with pytest.raises(ValueError, match="headless Codex launches aren't smart-routed"):
        launch_argv("codex", "on", load_manifest(FIXTURE).tasks[0])
    runner, processes = build_runner(tmp_path)
    runner.harness = "codex"
    with pytest.raises(ValueError, match="Codex demo isn't supported yet"):
        runner.run()
    assert not processes


@pytest.mark.parametrize("missing", ["later_child", "root", "result"])
def test_whole_tree_terminal_usage_catches_missing_stream_data(missing):
    root = message("root", input_tokens=40, output_tokens=1)
    first = message("first", "system.ai.cheap", parent="spawn", input_tokens=20, output_tokens=1)
    later = message("later", "system.ai.cheap", parent="spawn", input_tokens=30, output_tokens=1)
    terminal = result_event(root, first, later)
    terminal["modelUsage"]["system.ai.main"]["outputTokens"] = 25
    terminal["modelUsage"]["system.ai.cheap"]["outputTokens"] = 50
    terminal["usage"] = root["message"]["usage"]  # Result.usage deliberately excludes children.
    accounting = StreamAccounting(PRICES)
    for event in [root, first, later]:
        if missing == "root" and event is root or missing == "later_child" and event is later:
            continue
        accounting.add(event)
    if missing != "result":
        accounting.add(terminal)
    summary = accounting.summary()
    assert summary["partial"] and summary["cost_usd"] is None
    assert not summary["usage_crosscheck"]["matches"]
    if missing != "result":
        assert summary["known_cost_usd"] == pytest.approx(
            (40 * 5 + 25 * 25 + 50 * 1 + 50 * 5) / 1_000_000
        )
        assert summary["accounting_source"] == "terminal_modelUsage"
        assert summary["models"]["main"]["tokens"]["output"] == 25


def test_terminal_usage_supersedes_earlier_result_and_prices_real_output_not_placeholders():
    root = message("root", input_tokens=10, output_tokens=1)
    child = message("child", "system.ai.cheap", parent="spawn", input_tokens=20, output_tokens=1)
    accounting = StreamAccounting(PRICES)
    accounting.add(root)
    accounting.add(result_event(root))
    accounting.add(child)
    terminal = result_event(root, child)
    terminal["modelUsage"]["system.ai.main"]["outputTokens"] = 100
    terminal["modelUsage"]["system.ai.cheap"]["outputTokens"] = 50
    accounting.add(terminal)
    summary = accounting.summary()
    assert not summary["partial"]
    assert summary["usage_crosscheck"]["matches"]
    assert summary["cost_usd"] == pytest.approx((10 * 5 + 100 * 25 + 20 + 50 * 5) / 1_000_000)
    assert summary["tokens"] == 180


@pytest.mark.parametrize(
    "flags,state",
    [
        ((), "enabled_with_runtime_hook"),
        (("--no-routing-proof",), "routing_not_proven"),
        (("--routing-disabled",), "disabled"),
    ],
)
def test_on_comparison_needs_positive_routing_evidence(tmp_path, flags, state):
    runner, _ = build_runner(tmp_path, flags=flags)
    report = runner.run()
    on = next(row for row in report["sessions"] if row["arm"] == "on")
    assert on["routing"]["state"] == state
    assert report["comparison_valid"] is (state == "enabled_with_runtime_hook")
    if state == "enabled_with_runtime_hook":
        assert report["delta_usd"] is not None
        assert on["routing"]["decision_count"] == 0
        assert any("no routing decisions made" in text for text in report["warnings"])
    else:
        assert report["delta_usd"] is None and report["delta_pct"] is None
        assert "Comparison INVALID" in (runner.directory / "report.md").read_text()


def test_stale_or_other_session_routing_log_is_not_positive_proof(tmp_path):
    evidence = RoutingEvidence(tmp_path, 100, session_id="this-session")
    evidence.observe_records(
        [
            {"type": "decision", "session_id": "other", "at": 101, "selected_model": "cheap"},
            {"type": "decision", "session_id": "this-session", "at": 80, "selected_model": "cheap"},
        ]
    )
    assert not evidence.document()["enabled_proven"]
    evidence.observe_records(
        [{"type": "decision", "session_id": "this-session", "at": 101, "selected_model": "cheap"}]
    )
    assert evidence.document()["enabled_proven"]
    evidence.observe_records(
        [
            {
                "type": "route_validation",
                "session_id": "this-session",
                "at": 102,
                "routing_disabled": True,
            }
        ]
    )
    assert not evidence.document()["enabled_proven"]


@pytest.mark.parametrize("baseline", [None, "", "inherited-bearer"])
def test_configured_pat_is_applied_before_fetch_and_environment_is_restored(monkeypatch, baseline):
    if baseline is None:
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    else:
        monkeypatch.setenv("DATABRICKS_BEARER", baseline)
    monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
    monkeypatch.setattr(
        databricks,
        "resolve_pat_token",
        lambda profile: "configured-pat" if profile == "pat-profile" else None,
    )
    seen = []

    def silent(workspace, profile):
        seen.append((profile, os.environ.get("DATABRICKS_BEARER")))
        return os.environ["DATABRICKS_BEARER"]

    monkeypatch.setattr(databricks, "fetch_databricks_token_without_reauth", silent)
    assert noninteractive_token(
        {"use_pat": True, "profile": "pat-profile"}, "https://workspace.invalid"
    ) == (baseline or "configured-pat")
    assert seen == [("pat-profile", baseline or "configured-pat")]
    assert os.environ.get("DATABRICKS_BEARER") == baseline


def test_normal_and_custom_cli_auth_never_call_login_backends(monkeypatch):
    calls = []

    def forbidden(*args, **kwargs):
        raise AssertionError("Interactive credential path called.")

    monkeypatch.setattr(custom_oauth, "get_custom_client_token", forbidden)
    monkeypatch.setattr(databricks, "get_databricks_token", forbidden)
    monkeypatch.setattr(databricks, "_browser_login", forbidden)
    monkeypatch.setattr(
        databricks,
        "fetch_databricks_token_without_reauth",
        lambda workspace, profile: calls.append(profile) or "cached",
    )
    assert noninteractive_token({"profile": "normal"}, "https://workspace.invalid") == "cached"
    monkeypatch.setenv(custom_oauth.CUSTOM_OAUTH_CLI_ENV_VAR, "1")
    assert (
        noninteractive_token(
            {"profile": "stale", "custom_oauth": {"profile": "custom"}}, "https://workspace.invalid"
        )
        == "cached"
    )
    assert calls == ["normal", "custom"]


@pytest.mark.parametrize("cache_state", ["missing", "expired", "refreshed"])
def test_custom_sdk_uses_only_cached_grant_without_consent(tmp_path, monkeypatch, cache_state):
    from databricks.sdk import oauth

    monkeypatch.delenv(custom_oauth.CUSTOM_OAUTH_CLI_ENV_VAR, raising=False)
    path = tmp_path / "token-cache.json"
    if cache_state != "missing":
        path.write_text('{"token":{"access_token":"old"}}')
    saved = []

    def token():
        if cache_state == "expired":
            raise ValueError("refresh grant rejected")
        return SimpleNamespace(access_token="fresh", as_dict=lambda: {"access_token": "fresh"})

    cache = SimpleNamespace(
        filename=str(path),
        load=lambda: None if cache_state == "missing" else SimpleNamespace(token=token),
        save=lambda credentials: saved.append(credentials),
    )
    monkeypatch.setattr(oauth, "TokenCache", lambda **kwargs: cache)
    monkeypatch.setattr(
        oauth,
        "get_workspace_endpoints",
        lambda workspace: SimpleNamespace(token_endpoint="https://auth.invalid/token"),
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("New OAuth consent initiated.")

    monkeypatch.setattr(oauth, "OAuthClient", forbidden)
    state = {
        "custom_oauth": {
            "client_id": "fixture",
            "redirect_url": "http://localhost:8020",
            "scopes": ["offline_access", "all-apis"],
        }
    }
    if cache_state == "refreshed":
        assert noninteractive_token(state, "https://workspace.invalid") == "fresh"
        assert len(saved) == 1
    else:
        with pytest.raises(RuntimeError, match="run `ug claude` once to sign in"):
            noninteractive_token(state, "https://workspace.invalid")
        assert not saved


def test_expired_cli_credentials_fail_without_retrying_login(monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError("token expired")

    monkeypatch.setattr(databricks, "fetch_databricks_token_without_reauth", unavailable)
    with pytest.raises(RuntimeError, match="run `ug claude` once to sign in") as failure:
        noninteractive_token({"profile": "fixture"}, "https://workspace.invalid")
    assert str(failure.value) == SIGN_IN_HINT


def test_actual_workdir_settings_win_over_shell_context_without_chdir(tmp_path, monkeypatch):
    shell, workdir = tmp_path / "shell", tmp_path / "agent"
    for directory, model in [(shell, "external.provider.model"), (workdir, "system.ai.main")]:
        (directory / ".claude").mkdir(parents=True)
        (directory / ".claude" / "settings.json").write_text(
            json.dumps({"model": model, "env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": model}})
        )
    profile = tmp_path / "ucode-settings.json"
    profile.write_text(
        json.dumps(
            {"env": {"ANTHROPIC_BASE_URL": "https://workspace.invalid/ai-gateway/anthropic"}}
        )
    )
    user = tmp_path / "user.json"
    user.write_text("{}")
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", profile)
    monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", user)
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(Path, "cwd", classmethod(lambda cls: shell))

    def no_chdir(*args):
        raise AssertionError("Process-wide chdir is forbidden.")

    monkeypatch.setattr(os, "chdir", no_chdir)
    state = {"workspace": "https://workspace.invalid"}
    actual = source_configuration(state, "claude", cwd=workdir)
    assert actual.models == ("system.ai.main", "system.ai.main")
    assert source_configuration(state, "claude").models[0] == "external.provider.model"
    monkeypatch.setattr(
        databricks, "fetch_databricks_token_without_reauth", lambda *args: "synthetic"
    )
    monkeypatch.setattr(
        databricks,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: databricks.AnthropicModelCatalog(["system.ai.main"], {}),
    )
    from ucode.os_compatibility import subprocess_cross_os

    monkeypatch.setattr(
        subprocess_cross_os,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout="3.0.0", returncode=0),
    )
    from ucode.smart_routing.demo import preflight as preflight_module

    monkeypatch.setattr(preflight_module, "executable", lambda name: sys.executable)
    inventory = WorkspaceGateway(state, workdirs=(workdir,)).inventory("claude", None)
    assert inventory.main_model == "system.ai.main" and inventory.defaults == ["system.ai.main"]


def test_probe_plan_follows_validation_and_excludes_unoffered_or_ineligible_models():
    events = []

    class Client(FakeGateway):
        def __init__(self):
            super().__init__()
            self.routes.append("system.ai.ineligible")
            self.listed = [*self.routes, "system.ai.extra"]

        def validate(self, harness, models):
            assert not self.probes
            events.append("validate")
            return {
                "is_supported": True,
                "eligible_route_options": [
                    {"model": "system.ai.cheap"},
                    {"model": "system.ai.extra"},
                ],
                "ineligible_route_options": [
                    {"model": "system.ai.main"},
                    {"model": "system.ai.ineligible"},
                ],
            }, None

        def probe(self, harness, model):
            assert any(value.startswith("Planned billable") for value in events)
            return super().probe(harness, model)

    client = Client()
    result = preflight(None, client, harnesses=("claude",), announce=events.append)
    assert result.blocked
    unknown = [row for row in result.checks if row["check"] == "callable: system.ai.ineligible"]
    assert unknown[0]["ok"] is None
    assert client.probes == [("claude", "system.ai.main"), ("claude", "system.ai.cheap")]
    assert result.document()["billable_probes_planned"] == 2
    assert any("2 (claude 2)" in value for value in events)
    assert "token-cache" in events[0]


def _not_running(pid: int) -> bool:
    # SIGKILL delivery to a grandchild is asynchronous even after its parent is reaped.
    deadline = time.monotonic() + 5
    wait = threading.Event()
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        status = Path(f"/proc/{pid}/stat")
        try:
            if status.is_file() and status.read_text().split()[2] == "Z":
                return True
        except FileNotFoundError:
            return True
        if time.monotonic() >= deadline:
            return False
        wait.wait(0.01)


def _sleeping_tree(pid_file: Path) -> str:
    return (
        "import subprocess,sys,time\nfrom pathlib import Path\n"
        "child=subprocess.Popen([sys.executable,'-I','-c','import time; time.sleep(60)'])\n"
        f"Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "time.sleep(60)\n"
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group termination assertion")
def test_verifier_timeout_kills_candidate_grandchildren(tmp_path):
    root = tmp_path / "content"
    script = root / "verifiers" / "fix" / "verify.py"
    script.parent.mkdir(parents=True)
    pid_file = tmp_path / "child.pid"
    script.write_text(_sleeping_tree(pid_file))
    work = tmp_path / "workdir"
    work.mkdir()
    result = verify(
        DemoSource(root, None, False),
        load_manifest(FIXTURE).tasks[0],
        work,
        work,
        dict(os.environ),
        timeout=1,
    )
    assert not result["passed"]
    assert pid_file.is_file() and _not_running(int(pid_file.read_text()))


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group termination assertion")
def test_standalone_candidate_timeout_kills_its_group(tmp_path):
    support = Path(__file__).parents[1] / "demo" / "smart-router" / "verifiers" / "_support.py"
    helpers = runpy.run_path(str(support))
    pid_file = tmp_path / "child.pid"
    with pytest.raises(subprocess.TimeoutExpired):
        helpers["_run_candidate"](
            [sys.executable, "-I", "-c", _sleeping_tree(pid_file)], tmp_path, dict(os.environ), 1
        )
    assert pid_file.is_file() and _not_running(int(pid_file.read_text()))


@pytest.mark.skipif(os.name == "nt", reason="POSIX signal delivery assertion")
def test_verifier_sigint_reaps_group(tmp_path):
    root = tmp_path / "content"
    script = root / "verifiers" / "fix" / "verify.py"
    script.parent.mkdir(parents=True)
    pid_file = tmp_path / "child.pid"
    script.write_text(_sleeping_tree(pid_file))
    work = tmp_path / "workdir"
    work.mkdir()
    driver = """
import os, signal, sys, threading, time
from pathlib import Path
from ucode.smart_routing.demo.content import DemoSource, DemoTask
from ucode.smart_routing.demo.runner import verify
root, work, pid = map(Path, sys.argv[1:])
def interrupt():
    deadline = time.monotonic() + 10
    while not pid.is_file() and time.monotonic() < deadline:
        threading.Event().wait(0.01)
    os.kill(os.getpid(), signal.SIGINT)
threading.Thread(target=interrupt, daemon=True).start()
try:
    verify(DemoSource(root, None, False), DemoTask('fix','fixture','S','fix',10,2,0), work, work, dict(os.environ), timeout=15)
except KeyboardInterrupt:
    raise SystemExit(0)
raise SystemExit(1)
"""
    completed = subprocess.run(
        [sys.executable, "-I", "-c", driver, str(root), str(work), str(pid_file)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert _not_running(int(pid_file.read_text()))


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group termination assertion")
def test_outer_timeout_forwards_termination_to_nested_candidate_group(tmp_path):
    support = Path(__file__).parents[1] / "demo" / "smart-router" / "verifiers" / "_support.py"
    root = tmp_path / "content"
    script = root / "verifiers" / "fix" / "verify.py"
    script.parent.mkdir(parents=True)
    pid_file = tmp_path / "child.pid"
    program = _sleeping_tree(pid_file)
    script.write_text(
        f"import os,runpy,sys\nfrom pathlib import Path\nhelpers=runpy.run_path({str(support)!r})\nhelpers['_run_candidate']([sys.executable,'-I','-c',{program!r}],Path.cwd(),dict(os.environ),60)\n"
    )
    work = tmp_path / "workdir"
    work.mkdir()
    result = verify(
        DemoSource(root, None, False),
        load_manifest(FIXTURE).tasks[0],
        work,
        work,
        dict(os.environ),
        timeout=1,
    )
    assert not result["passed"]
    assert pid_file.is_file() and _not_running(int(pid_file.read_text()))


def test_partial_message_delta_updates_live_cost_before_terminal_result():
    accounting = StreamAccounting(PRICES)
    starting = message("root", input_tokens=10, output_tokens=1)["message"]
    accounting.add(
        {"type": "stream_event", "event": {"type": "message_start", "message": starting}}
    )
    accounting.add(
        {
            "type": "stream_event",
            "event": {"type": "message_delta", "usage": {"output_tokens": 100}},
        }
    )
    assert accounting.summary()["known_cost_usd"] == pytest.approx((10 * 5 + 100 * 25) / 1_000_000)
    accounting.add({"type": "stream_event", "event": {"type": "message_stop"}})
    accounting.add({"type": "assistant", "message": starting})
    accounting.add(result_event(message("root", input_tokens=10, output_tokens=100)))
    assert not accounting.summary()["partial"]
    assert accounting.summary()["tokens"] == 110


def test_cost_cap_observes_partial_usage_without_waiting_for_terminal_result(tmp_path):
    runner, processes = build_runner(tmp_path, flags=("--partial-expensive",), cap=0.01)
    report = runner.run()
    assert all(row["status"] == "cost_cap" for row in report["sessions"])
    assert all(proc.poll() is not None for proc in processes)
    assert all(row["accounting"]["terminal_model_usage"] is None for row in report["sessions"])
    assert report["delta_usd"] is None


@pytest.mark.parametrize("defect", ["wrong_cwd", "stale_plugin", "missing_agents"])
def test_init_plugin_metadata_must_belong_to_this_launch(tmp_path, defect):
    started = time.time()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    plugin = tmp_path / "claude-v2-fixture" / "plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    manifest = plugin / ".claude-plugin" / "plugin.json"
    manifest.write_text('{"name":"ug-smart-router"}')
    (plugin / "agents").mkdir()
    (plugin / "agents" / "worker.md").write_text("fixture")
    (plugin.parent / "env.json").write_text("{}")
    (plugin.parent / "env.validation.json").write_text('{"routing_disabled":false}')
    if defect == "stale_plugin":
        os.utime(manifest, (started - 60, started - 60))
    event = {
        "type": "system",
        "subtype": "init",
        "session_id": "session",
        "cwd": str(tmp_path if defect == "wrong_cwd" else workdir),
        "plugins": [{"name": "ug-smart-router", "path": str(plugin)}],
        "agents": [] if defect == "missing_agents" else ["ug-smart-router:worker"],
    }
    evidence = RoutingEvidence(workdir, started)
    evidence.observe_init(event)
    assert not evidence.document()["enabled_proven"]


def test_malformed_live_controls_revoke_previously_captured_routing_proof(tmp_path):
    native = tmp_path / "claude-v2-fixture"
    native.mkdir()
    controls = native / "env.json"
    controls.write_text("{}")
    (native / "env.validation.json").write_text('{"routing_disabled":false}')
    started = time.time()
    (tmp_path / "claude-smart-routing-canary.json").write_text(
        json.dumps({"session_id": "this-session", "at": time.time()})
    )
    evidence = RoutingEvidence(
        tmp_path, started, session_id="this-session", plugin=native / "plugin", init_verified=True
    )
    evidence.refresh_controls()
    assert evidence.document()["enabled_proven"]
    controls.write_text("{malformed")
    evidence.refresh_controls()
    assert not evidence.document()["enabled_proven"]
