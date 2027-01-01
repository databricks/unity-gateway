"""Keep the black-box suite independent of application internals and test doubles."""

import ast
import concurrent.futures
import functools
import http.client
import importlib.util
import io
import itertools
import json
import math
import operator
import os
import re
import runpy
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.run_integration import select_marker
from tests.integration.utils import model_names
from tests.integration.utils.constants import CLAUDE_TEST_MODEL
from tests.integration.utils.desktop import assert_desktop_model_labels, desktop_config_library
from tests.integration.utils.harness import UserSession, _without_models, clean_environment
from tests.integration.utils.managed import assert_no_managed_config


def _markers(nodes):
    return {
        node.attr
        for root in nodes
        for node in ast.walk(root)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Attribute)
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "pytest"
        and node.value.attr == "mark"
    }


@pytest.mark.parametrize("policy", ["true", "false"])
@pytest.mark.parametrize("failing", ["", "npm", "uv", "sudo", "bwrap"])
def test_native_mod_setup_propagates_parallel_failures(policy, failing):
    job = _workflow("ci.yml").split("  claude-mod:\n", 1)[1].split("\n  vscode-extension:", 1)[0]
    step = job.split("      - name: Install Claude and prepare native tests\n", 1)[1]
    script = textwrap.dedent(step.split("        run: |\n", 1)[1].split("\n      - ", 1)[0])
    functions = "\n".join(
        f'{name}() {{ echo {name}; [ "$FAILING" != {name} ]; }}'
        for name in ("npm", "uv", "sudo", "bwrap")
    )
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run(
        [bash, "-e", "-c", functions + "\n" + script],
        env={
            **os.environ,
            "FAILING": failing,
            "MANAGED_POLICY": policy,
            "UCODE_TEST_CLAUDE_VERSION": "2.1.325",
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    expected_failure = failing in {"npm", "uv"} or (
        policy == "true" and failing in {"sudo", "bwrap"}
    )
    assert (result.returncode != 0) == expected_failure, result.stderr
    if not expected_failure:
        recorded = result.stdout.splitlines()
        assert "npm" in recorded and "uv" in recorded
        assert ("bwrap" in recorded) == (policy == "true")


def test_integration_model_ledger_captures_before_session_cleanup():
    source = (Path(__file__).parent / "integration/conftest.py").read_text()
    assert 'os.environ.get("UG_MODEL_LEDGER")' in source
    assert source.index("record_case_usage(user") < source.index('"cleanup-revert"')
    assert 'request.node.get_closest_marker("workspace_switch")' in source


def test_windows_desktop_experiment_keeps_visible_setup_before_the_restart_gate():
    source = Path(__file__).parent / "integration/test_ug_codex_desktop_windows.py"
    cases = source.read_text().split("    with WindowsApp(")[1:]
    assert len(cases) == 4
    for case in cases:
        setup = case.index("wait_for_windows_setup(app)")
        assert setup < case.index('app.click("ControlType.Button", "Continue")', setup)
        assert case.index("wait_for_windows_sandbox(app") < case.index(
            "app.wait_for_setup_restart("
        )
        assert case.index("app.wait_for_setup_restart(") < case.index(
            'app.mark_setup_phase("first-interaction-start")'
        )


def test_windows_uia_observer_is_compiled_before_desktop_launch():
    workflow = _workflow("integration.yml")
    windows_job = workflow.split("  codex-desktop-windows:\n", 1)[1]
    assert windows_job.index("Compile UIA diagnostic observer") < windows_job.index(
        "Complete a Codex turn in the desktop app"
    )
    observer = windows_job.split("      - name: Compile UIA diagnostic observer\n", 1)[1].split(
        "      - name: Complete a Codex turn", 1
    )[0]
    assert observer.count("UG_UIA_PROBE_ASSEMBLY=") == 1
    assert re.search(
        r"if \(Test-Path -LiteralPath \$observer\) \{\s*"
        r'"UG_UIA_PROBE_ASSEMBLY=\$observer" \| Out-File[^\n]*\n\s*\}',
        observer,
    )
    assert "shell: powershell" in observer


def test_unit_shards_upload_junit_evidence_even_when_a_test_fails():
    workflow = _workflow("ci.yml")
    report = workflow.split("      - &unit-report\n", 1)[1].split("\n\n  unit-windows:", 1)[0]
    assert "if: ${{ !cancelled() }}" in report
    assert "${{ runner.temp }}/junit.xml" in report


def test_quota_diagnostics_emit_only_rate_and_caller_permission_fields():
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    assert script.is_file()
    diagnostics = runpy.run_path(str(script))
    service = {
        "config": {
            "rate_limits": [
                {
                    "key": "RATE_LIMIT_KEY_SERVICE_PRINCIPAL",
                    "principal": "caller-id",
                    "requests": 4,
                },
                {"key": "RATE_LIMIT_KEY_SERVICE_PRINCIPAL", "principal": "other-id", "tokens": 8},
            ],
            "secret": "never-print",
        }
    }
    summary = diagnostics["summarize_service"](service, "caller-id")
    assert summary == [
        {"key": "RATE_LIMIT_KEY_SERVICE_PRINCIPAL", "requests": 4, "applies_to_caller": True},
        {"key": "RATE_LIMIT_KEY_SERVICE_PRINCIPAL", "tokens": 8, "applies_to_caller": False},
    ]
    assert "never-print" not in repr(summary)
    assert "caller-id" not in repr(summary)


def test_staging_provider_quota_reports_only_safe_rate_fields(monkeypatch):
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    diagnostics = runpy.run_path(str(script))
    calls = []

    def read(host, token, path):
        calls.append(path)
        return 200, {
            "config": {
                "rate_limits": [
                    {"key": "SERVICE_PRINCIPAL", "principal": "caller-id-secret", "tokens": 1000}
                ],
                "secret": "private-secret",
            }
        }

    monkeypatch.setitem(diagnostics["provider_limits"].__globals__, "read_api", read)
    result = diagnostics["provider_limits"](
        "https://workspace", "token", "catalog.schema.service", "caller-id-secret"
    )
    assert calls == ["/api/2.1/unity-catalog/model-provider-services/catalog.schema.service"]
    assert result == {
        "status": 200,
        "rate_limits_present": True,
        "rate_limits": [{"key": "SERVICE_PRINCIPAL", "tokens": 1000, "applies_to_caller": True}],
    }
    assert "private" not in repr(result) and "caller-id-secret" not in repr(result)


def test_staging_provider_quota_does_not_treat_denial_as_no_limit(monkeypatch):
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    provider_limits = runpy.run_path(str(script))["provider_limits"]
    monkeypatch.setitem(provider_limits.__globals__, "read_api", lambda *args: (403, None))
    assert provider_limits("https://workspace", "token", "catalog.schema.service", "caller") == {
        "status": 403,
        "rate_limits_present": None,
        "rate_limits": [],
    }


def test_staging_provider_quota_uses_existing_m2m_and_no_inference(monkeypatch, capsys):
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    provider_main = runpy.run_path(str(script))["main"]
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://private.example")
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "private-client")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "private-secret")
    monkeypatch.setenv("UG_COWORK_PROVIDER", "catalog.schema.service")
    monkeypatch.setitem(
        sys.modules,
        "run_integration",
        SimpleNamespace(mint_m2m_token=lambda *args: "private-token"),
    )
    calls = []
    monkeypatch.setitem(
        provider_main.__globals__,
        "provider_limits",
        lambda host, token, provider, caller: (
            calls.append((host, token, provider, caller)) or {"status": 200}
        ),
    )
    provider_main(provider_only=True)
    assert len(calls) == 1
    assert json.loads(capsys.readouterr().out) == {"status": 200}


def test_quota_diagnostics_report_malformed_json_without_failing(monkeypatch):
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    diagnostics = runpy.run_path(str(script))

    class Response(io.BytesIO):
        status = 200

    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout: Response(b"not-json"))
    assert diagnostics["read_api"]("https://private.example", "token", "/api") == (
        "invalid-json",
        None,
    )


def test_quota_diagnostics_report_truncated_response_without_failing(monkeypatch):
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    diagnostics = runpy.run_path(str(script))

    class Response(io.BytesIO):
        status = 200

        def read(self, *args):
            raise http.client.IncompleteRead(b"partial", 20)

    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout: Response())
    assert diagnostics["read_api"]("https://private.example", "token", "/api") == (
        "incomplete-read",
        None,
    )


@pytest.mark.parametrize("error", [ConnectionResetError("connection"), TimeoutError("timeout")])
def test_quota_diagnostics_report_connection_failures_without_failing(monkeypatch, error):
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    diagnostics = runpy.run_path(str(script))

    def fail(request, timeout):
        raise error

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    assert diagnostics["read_api"]("https://private.example", "token", "/api") == (
        "connection-error",
        None,
    )


def test_quota_diagnostics_handle_absent_optional_rate_configuration():
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    diagnostics = runpy.run_path(str(script))
    assert diagnostics["summarize_service"]({"config": None}, "caller") == []
    assert diagnostics["summarize_endpoint"]({"ai_gateway": None}, "caller") == []


def test_quota_diagnostics_read_ai_gateway_endpoint_limits():
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    diagnostics = runpy.run_path(str(script))
    endpoint = {"ai_gateway": {"rate_limits": [{"key": "endpoint", "calls": 9}]}}
    assert diagnostics["summarize_endpoint"](endpoint, "caller-id") == [
        {"key": "endpoint", "calls": 9}
    ]


def test_quota_diagnostics_use_m2m_and_do_not_print_credentials(monkeypatch, capsys):
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    main = runpy.run_path(str(script))["main"]
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://private.example")
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "private-id")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "private-secret")
    monkeypatch.setitem(
        sys.modules,
        "run_integration",
        SimpleNamespace(mint_m2m_token=lambda host, caller, secret: "private-token"),
    )
    monkeypatch.setitem(main.__globals__, "read_api", lambda host, token, path: (403, None))
    monkeypatch.setitem(main.__globals__, "probe_model", lambda *args: [])
    main()
    output = capsys.readouterr().out
    assert "model_service_status" in output and "403" in output
    for value in ("private.example", "private-id", "private-secret", "private-token"):
        assert value not in output


@pytest.mark.parametrize(("config", "present"), [({}, False), ({"rate_limits": []}, True)])
def test_quota_diagnostics_distinguish_omitted_from_empty_limits(
    monkeypatch, capsys, config, present
):
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    main = runpy.run_path(str(script))["main"]
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://private.example")
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "caller")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "secret")
    monkeypatch.setitem(
        sys.modules, "run_integration", SimpleNamespace(mint_m2m_token=lambda *args: "token")
    )
    monkeypatch.setitem(
        main.__globals__, "read_api", lambda host, token, path: (200, {"config": config})
    )
    monkeypatch.setitem(main.__globals__, "probe_model", lambda *args: [])
    main()
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert rows[0]["model_service_rate_limits_present"] is present


def test_claude_quota_diagnostics_include_models_used_by_managed_fixtures(monkeypatch, capsys):
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    main = runpy.run_path(str(script))["main"]
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://private.example")
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "caller")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "secret")
    monkeypatch.setitem(
        sys.modules, "run_integration", SimpleNamespace(mint_m2m_token=lambda *args: "token")
    )
    monkeypatch.setitem(main.__globals__, "read_api", lambda *args: (403, None))
    monkeypatch.setitem(main.__globals__, "probe_model", lambda *args: [])
    main()
    models = {json.loads(line)["model"] for line in capsys.readouterr().out.splitlines()}
    assert {"system.ai.claude-opus-4-8", "system.ai.claude-sonnet-4-6"} <= models


def test_quota_probe_runs_exactly_three_concurrent_requests_and_redacts(monkeypatch):
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    probe = runpy.run_path(str(script))["probe_model"]
    barrier = threading.Barrier(3)
    requests = []

    class Response(io.BytesIO):
        status = 200
        headers = {
            "x-request-id": "request-id",
            "x-ratelimit-remaining": "3",
            "authorization": "secret",
        }

    def urlopen(request, timeout):
        requests.append(request)
        barrier.wait(timeout=5)
        return Response(b"{}")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    results = probe("https://private.example", "secret-token", "gpt-6-sol", "codex")
    assert len(requests) == len(results) == 3
    assert all(row["status"] == 200 and row["latency_ms"] >= 0 for row in results)
    assert all(
        row["headers"] == {"x-request-id": "request-id", "x-ratelimit-remaining": "3"}
        for row in results
    )
    assert all(request.full_url.endswith("/ai-gateway/codex/v1/responses") for request in requests)
    assert all(json.loads(request.data)["model"] == "system.ai.gpt-6-sol" for request in requests)
    assert "private.example" not in repr(results) and "secret" not in repr(results)


def test_quota_probe_rejects_unknown_agent_without_sending_requests(monkeypatch):
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    probe = runpy.run_path(str(script))["probe_model"]
    requests = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: requests.append(args))
    with pytest.raises(ValueError, match="agent"):
        probe("https://private.example", "secret-token", "gpt-6-sol", "unknown")
    assert not requests


def test_quota_probe_marks_truncated_response_without_claiming_success(monkeypatch):
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    probe = runpy.run_path(str(script))["probe_model"]

    class Response(io.BytesIO):
        status = 200
        headers = {"x-request-id": "request-id"}

        def read(self, *args):
            raise http.client.IncompleteRead(b"partial", 20)

    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout: Response())
    results = probe("https://private.example", "secret-token", "gpt-6-sol", "codex")
    assert len(results) == 3
    assert all(row["status"] == 200 and row["error"] == "incomplete-read" for row in results)


def test_quota_probe_records_connection_errors_without_retry(monkeypatch):
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    probe = runpy.run_path(str(script))["probe_model"]
    requests = []

    def disconnected(request, timeout):
        requests.append(request)
        raise ConnectionResetError("private diagnostic")

    monkeypatch.setattr(urllib.request, "urlopen", disconnected)
    results = probe("https://private.example", "secret-token", "gpt-6-sol", "codex")
    assert len(requests) == len(results) == 3
    assert all(row["status"] == "transport-error" for row in results)
    assert "private diagnostic" not in repr(results)


def test_quota_probe_never_retries_429(monkeypatch):
    script = Path(__file__).parent.parent / "scripts/managed_quota_diagnostics.py"
    probe = runpy.run_path(str(script))["probe_model"]
    requests = []

    def rejected(request, timeout):
        requests.append(request)
        raise urllib.error.HTTPError(request.full_url, 429, "limited", {"Retry-After": "9"}, None)

    monkeypatch.setattr(urllib.request, "urlopen", rejected)
    results = probe("https://private.example", "secret-token", "gpt-5-6-sol", "codex")
    assert len(requests) == len(results) == 3
    assert all(row["status"] == 429 and row["headers"]["retry-after"] == "9" for row in results)


def test_managed_quota_probe_runs_once_after_gate_without_blocking_e2e():
    ci = _workflow("ci.yml").split("\njobs:\n", 1)[1]
    jobs = dict(re.findall(r"(?ms)^  ([a-z0-9-]+):\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)", ci))
    job = jobs["managed-quota-probe"]
    assert "needs: [security-gate, integration]" in job
    assert _requires_gate_success(job)
    assert (
        "if: ${{ always() && !cancelled() && needs.security-gate.result == 'success' && "
        "(github.event_name == 'workflow_dispatch' || github.event_name == 'schedule') }}"
    ) in job
    assert "continue-on-error: true" in job
    assert "timeout-minutes: 10" in job
    assert "python scripts/managed_quota_diagnostics.py" in job
    assert "UCODE_TEST_WORKSPACE: ${{ secrets.E2E_ADMIN_WORKSPACE }}" in job
    assert "DATABRICKS_CLIENT_ID: ${{ secrets.E2E_ADMIN_SP_CLIENT_ID }}" in job
    assert "DATABRICKS_CLIENT_SECRET: ${{ secrets.E2E_ADMIN_SP_CLIENT_SECRET }}" in job
    for name in ("e2e", "integration", "required-e2e"):
        assert "managed-quota-probe" not in jobs[name]
    for name in ("managed", "codex-desktop-macos", "codex-desktop-windows"):
        assert "managed-quota-diagnostics" not in _integration_jobs()[name]


@pytest.mark.parametrize(
    ("name", "value"),
    [("AGY_CLI_DISABLE_AUTO_UPDATE", "true"), ("CODEX_SPARKLE_ENABLED", "false")],
)
def test_isolated_sessions_disable_agent_updates(tmp_path, monkeypatch, name, value):
    monkeypatch.setenv(name, "1")

    assert clean_environment(tmp_path)[name] == value


def test_isolated_sessions_share_npm_download_cache_without_inheriting_npm_settings(
    tmp_path, monkeypatch
):
    cache = str(tmp_path / "public-npm-cache")
    monkeypatch.setenv("NPM_CONFIG_CACHE", "agent-installer-cache")
    monkeypatch.setenv("UG_INTEGRATION_NPM_CACHE", cache)
    monkeypatch.setenv("NPM_CONFIG_USERCONFIG", str(tmp_path / "private.npmrc"))
    monkeypatch.setenv("NPM_TOKEN", "do-not-forward")

    env = clean_environment(tmp_path / "home")

    assert env["NPM_CONFIG_CACHE"] == cache
    assert "UG_INTEGRATION_NPM_CACHE" not in env
    assert "NPM_CONFIG_USERCONFIG" not in env
    assert "NPM_TOKEN" not in env
    assert env["HOME"] == str(tmp_path / "home")


@pytest.mark.parametrize("caller", ["launch", "live", "managed"])
def test_opencode_dependency_caches_save_only_from_trusted_main(caller):
    source = {
        "launch": _workflow("ci.yml"),
        "live": LIVE_STEPS.read_text(),
        "managed": _workflow("integration.yml").split("\n  managed-opencode:\n", 1)[1],
    }[caller]
    save = source.split("name: Save public OpenCode npm downloads\n", 1)[1]
    condition = save.split("if: ", 1)[1].splitlines()[0]
    assert "github.event_name == 'schedule'" in condition
    assert "github.ref == 'refs/heads/main'" in condition
    assert "||" not in condition
    if caller != "launch":
        assert "inputs.ref == ''" in condition


def test_claude_launch_smoke_does_not_inherit_repo_instructions(tmp_path, monkeypatch):
    from tests import test_e2e
    from ucode.agents import claude

    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "CLAUDE.md").write_text("repository instruction sentinel")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.chdir(repository)
    monkeypatch.setattr(test_e2e, "_require_binary", lambda _name: None)
    monkeypatch.setattr(claude, "write_tool_config", lambda *_args: None)
    # A real child checks its working-directory ancestry; no live model or credentials are needed.
    command = (
        "from pathlib import Path; "
        f"assert Path({str(repository)!r}) not in (Path.cwd(), *Path.cwd().parents); "
        "print('isolated')"
    )
    monkeypatch.setattr(claude, "validate_cmd", lambda _binary: [sys.executable, "-c", command])
    test_e2e.TestClaudeLaunch().test_launch_claude_per_model(
        ("opus", "system.ai.claude-opus-5-5"),
        scratch,
        monkeypatch,
        {},
        "https://example.invalid",
        "synthetic-token",
    )


def test_claude_gateway_cache_diagnostics_capture_missing_and_present_cache(tmp_path, monkeypatch):
    root, project = tmp_path / "session", tmp_path / "project"
    root.mkdir()
    project.mkdir()
    session = UserSession(root, project, Path(sys.executable), tmp_path / "artifacts")
    cache = session.home / ".claude/cache/gateway-models.json"
    output = session.artifacts / "claude-gateway-cache-diagnostics.json"

    session.record_claude_gateway_diagnostics(["model-a"])
    missing = json.loads(output.read_text())
    assert missing["path"] == str(cache)
    assert missing["expected_ids"] == ["model-a"]
    assert missing["contents"] is None
    assert missing["mtime_ns"] is None

    cache.parent.mkdir(parents=True)
    cache.write_text('{"models": []}')
    session.record_claude_gateway_diagnostics(["model-a"])
    captured = json.loads(output.read_text())
    assert captured["contents"] == '{"models": []}'
    assert captured["mtime_ns"] == cache.stat().st_mtime_ns

    secret = 'synthetic"credential\\with-escape'
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", secret)
    cache.write_text(json.dumps({"models": [{"id": secret}]}))
    session.record_claude_gateway_diagnostics(["model-a"])
    contents = json.loads(output.read_text())["contents"]
    assert json.loads(contents)["models"][0]["id"] == "<redacted>"
    assert secret not in contents


def test_claude_gateway_diagnostics_capture_native_startup_error(tmp_path):
    root, project = tmp_path / "session", tmp_path / "project"
    root.mkdir()
    project.mkdir()
    session = UserSession(root, project, Path(sys.executable), tmp_path / "artifacts")
    debug = session.home / "claude-discovery-debug.log"
    debug.write_bytes(b"GET /v1/models failed: TLS handshake timeout\ninvalid: \xff")

    session.record_claude_gateway_diagnostics(["model-a"])

    captured = json.loads((session.artifacts / "claude-gateway-cache-diagnostics.json").read_text())
    assert captured["contents"] is None
    assert captured["startup_debug_path"] == str(debug)
    assert captured["startup_debug_read_error"] is None
    assert "TLS handshake timeout" in captured["startup_debug_tail"]
    assert "�" in captured["startup_debug_tail"]


@pytest.mark.parametrize("unreadable", [False, True])
def test_claude_gateway_diagnostics_survive_missing_or_unreadable_startup_log(tmp_path, unreadable):
    root, project = tmp_path / "session", tmp_path / "project"
    root.mkdir()
    project.mkdir()
    session = UserSession(root, project, Path(sys.executable), tmp_path / "artifacts")
    if unreadable:
        (session.home / "claude-discovery-debug.log").mkdir()

    session.record_claude_gateway_diagnostics(["model-a"])

    captured = json.loads((session.artifacts / "claude-gateway-cache-diagnostics.json").read_text())
    assert captured["startup_debug_tail"] is None
    assert captured["startup_debug_read_error"] in (
        "FileNotFoundError",
        "IsADirectoryError",
        "PermissionError",
    )


def test_claude_gateway_diagnostics_redact_before_bounding_startup_log(tmp_path, monkeypatch):
    secret = "synthetic-startup-credential-" * 4
    monkeypatch.setenv("DATABRICKS_BEARER", secret)
    root, project = tmp_path / "session", tmp_path / "project"
    root.mkdir()
    project.mkdir()
    session = UserSession(root, project, Path(sys.executable), tmp_path / "artifacts")
    debug = session.home / "claude-discovery-debug.log"
    suffix = "y" * 15970 + "\nGET /v1/models: EOF"
    debug.write_text("x" * 17000 + secret + suffix)

    session.record_claude_gateway_diagnostics(["model-a"])

    captured = json.loads((session.artifacts / "claude-gateway-cache-diagnostics.json").read_text())
    tail = captured["startup_debug_tail"]
    assert len(tail) == 16000
    assert tail.endswith(suffix)
    assert "<redacted>" in tail
    assert "startup-credential" not in tail


def test_isolated_sessions_capture_proxy_diagnostics(tmp_path, monkeypatch):
    monkeypatch.setenv("UCODE_RELAYED_PROXY_DIAGNOSTICS", "0")
    root, project = tmp_path / "session", tmp_path / "project"
    root.mkdir()
    project.mkdir()
    session = UserSession(root, project, Path(sys.executable), tmp_path / "artifacts")

    started_ms = int(time.time() * 1000)
    result = session.run(
        "-c",
        "from ucode.gateway_proxy import log_proxy_diagnostic; "
        "log_proxy_diagnostic('request_start', request_id='diagnostic-check')",
    )

    prefix, payload = result.stderr.strip().split(" ", 1)
    assert prefix == "[ucode-relay]"
    event = json.loads(payload)
    assert started_ms <= event.pop("timestamp_ms") <= int(time.time() * 1000)
    assert event == {"event": "request_start", "request_id": "diagnostic-check"}
    recorded = json.loads((session.artifacts / "command-1.json").read_text())
    assert recorded["stderr"] == result.stderr


def test_integration_ci_pins_a_skills_capable_databricks_cli():
    from ucode.databricks import SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION

    action = (
        Path(__file__).parent.parent / ".github/actions/setup-test-tools/action.yml"
    ).read_text()
    assert "uses: databricks/setup-cli@bdb89f81c11a5bd647fd55b585b7c396ec68a25a" in action
    assert "version: ${{ inputs.databricks-cli-version }}" in action
    versions = re.findall(
        r"(?m)^ +databricks-cli-version: (\d+)\.(\d+)\.(\d+)\s*$",
        WORKFLOW.read_text() + LIVE_STEPS.read_text(),
    )
    assert versions
    assert all(
        tuple(map(int, version)) >= SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION for version in versions
    )
    assert 'cygpath -w "$RUNNER_TEMP/.bin" >> "$GITHUB_PATH"' in action
    # A stalled attempt must abort while retry budget remains.
    for setting in (
        "retry-max-time = 180",
        "max-time = 120",
        "speed-limit = 1024",
        "speed-time = 30",
    ):
        assert action.count(setting) == 2, setting
    assert "if: ${{ inputs.node == 'true' }}" in action
    assert "if: ${{ inputs.uv == 'true' }}" in action
    assert "if: ${{ inputs.databricks-cli-version != '' && runner.os != 'Windows' }}" in action
    assert action.index("Get-FileHash -Algorithm SHA256") < action.index("Expand-Archive")
    assert "Expand-Archive -LiteralPath $archive -DestinationPath $bin -Force" in action
    assert "& (Join-Path $bin 'databricks.exe') version --output json" in action
    assert "node-version: ${{ inputs.node-version }}" in action
    assert "cache: ${{ inputs.node-cache }}" in action
    assert "cache-dependency-path: ${{ inputs.node-cache-dependency-path }}" in action
    ci = (WORKFLOW.parent / "ci.yml").read_text()
    assert "node-cache: npm" in ci
    assert "node-cache-dependency-path: vscode-extension/package-lock.json" in ci
    assert "version: ${{ inputs.uv-version }}" in action
    assert "enable-cache: ${{ inputs.uv-enable-cache }}" in action
    assert "continue-on-error" not in action


def test_live_host_lanes_use_shared_databricks_cli_setup():
    jobs = _integration_jobs() | _cowork_jobs()
    setup = "- uses: ./.ug-ci-trusted/.github/actions/setup-test-tools"
    for name in (
        "cowork-inference-windows",
        "cowork-inference-macos",
        "cowork-inference-staging",
        "headless-windows",
        "managed",
        "managed-opencode",
        "dedicated-cuj",
        "codex-desktop-macos",
        "codex-desktop-windows",
    ):
        job = jobs[name]
        assert (
            job.index("- uses: actions/checkout@")
            < job.index("live-steps-checkout")
            < job.index(setup)
        ), name
        assert "databricks-cli-version: 1.17.0" in job, name
    assert "databricks-cli-version: 1.17.0" in LIVE_STEPS.read_text()
    assert setup in LIVE_STEPS.read_text()
    for workflow in ("ci.yml", "terminal-bench.yml", "harness-latest.yml"):
        source = (WORKFLOW.parent / workflow).read_text()
        assert "- uses: ./.github/actions/setup-test-tools" in source


def test_model_ledger_case_directories_do_not_collide():
    jobs = _integration_jobs()
    for job_name in ("managed-smart", "codex-desktop-macos", "codex-desktop-windows"):
        cases = _collect_integration_cases(_ci_marker_expression(jobs[job_name], "codex"))
        names = [re.sub(r"[^a-zA-Z0-9_.-]", "_", case.split("::")[-1]) for case in cases]
        assert len(names) == len(set(names)), job_name


def test_managed_smart_old_codex_pin_matches_the_version_aware_test():
    job = _integration_jobs()["managed"]
    pinned = re.search(r"@openai/codex@(\d+)\.(\d+)\.(\d+)", job)
    assert pinned, "The managed lane must pin the side-by-side old Codex"
    source = (Path(__file__).parent / "integration/test_ug_smart_routing_hooks.py").read_text()
    expected = re.search(r"assert installed_version == \((\d+), (\d+), (\d+)\)", source)
    assert expected, "The version-aware test must pin the installed old Codex"
    assert tuple(map(int, pinned.groups())) == tuple(map(int, expected.groups()))


def test_managed_smart_uses_a_cached_side_by_side_old_codex():
    job = _integration_jobs()["managed"]
    assert "Cache Codex 0.156.0" in job
    assert "codex-old-${{ runner.os }}-${{ runner.arch }}-node-22.19.0-0.156.0" in job
    assert "@openai/codex@0.156.0" in job
    assert "UG_INTEGRATION_OLD_CODEX_BIN_DIR" in job
    assert "env.UG_MODEL_LEDGER == 'smart'" in job


def test_managed_smart_overlap_keeps_model_guard_and_required_rollup():
    jobs = _integration_jobs()
    assert not re.search(r"(?m)^    needs:", jobs["managed-smart"])
    assert not re.search(r"(?m)^    needs:", jobs["codex-desktop-macos"])
    assert "if: ${{ !cancelled() && " in jobs["managed-smart"]
    assert "if: ${{ !cancelled() && " in jobs["codex-desktop-macos"]
    assert not re.search(r"(?m)^    needs:", jobs["codex-desktop-windows"])
    assert "max-parallel: 1" not in jobs["managed"]
    assert "managed-smart" in re.search(r"(?m)^    needs: (.*)$", jobs["cujs"]).group(1)
    assert "UG_MODEL_LEDGER: smart" in jobs["managed-smart"]
    assert "steps: *managed-steps" in jobs["managed-smart"]
    assert "name: Managed config · Codex · Smart routing" in jobs["managed-smart"]
    assert (
        "name: Managed config · ${{ matrix.agent == 'claude' && 'Claude' || 'Codex' }}"
        in jobs["managed"]
    )
    for lane in ("codex-desktop-macos", "codex-desktop-windows"):
        assert "UG_MODEL_LEDGER: desktop" in jobs[lane]
        assert '--lane "$UG_MODEL_LEDGER"' in jobs[lane]
        routed = jobs[lane.replace("desktop", "routing")]
        assert "needs: managed-smart" in routed
        assert "UG_MODEL_LEDGER: smart" in routed
        assert f"steps: *{lane}-steps" in routed
    assert '--lane "$UG_MODEL_LEDGER"' in jobs["managed"]


def test_managed_integration_ci_is_blocking():
    jobs = _integration_jobs()
    managed, smart, gate = jobs["managed"], jobs["managed-smart"], jobs["cujs"]
    assert "continue-on-error:" not in managed and "continue-on-error:" not in smart
    needs = re.search(r"(?m)^    needs: \[([^\]]+)\]$", gate)
    assert needs is not None
    assert {"managed", "managed-smart"} <= {job.strip() for job in needs.group(1).split(",")}
    assert (
        "if: ${{ always() && (github.event_name != 'pull_request' || "
        "github.event.pull_request.head.repo.full_name == github.repository) }}"
    ) in gate
    baseline = _collect_integration_cases(_ci_marker_expression(managed, "codex"))
    routing = _collect_integration_cases(_ci_marker_expression(smart, "codex"))
    assert not baseline & routing
    assert baseline | routing == _collect_integration_cases(
        "(managed_fixture or workspace_switch) and codex and not advisory"
    )
    equals_model_case = (
        "test_ug_codex_v2_routing.py::"
        "test_ug_codex_native_v2_plain_assignment_routing[managed-equals]"
    )
    assert equals_model_case not in baseline
    assert equals_model_case in routing
    fallback = (
        "test_ug_configure_managed_models.py::test_ug_configure_managed_codex_catalog_fallback"
    )
    assert f"{fallback}[routing-off]" in baseline
    assert f"{fallback}[routing-on]" in routing
    assert (
        "test_ug_configure_managed_models.py::test_managed_fixture_codex_smart_routing_banner"
        in routing
    )
    version_aware = (
        "test_ug_smart_routing_hooks.py::"
        "test_smart_router_managed_default_matches_codex_version_at_launch"
    )
    assert version_aware not in baseline
    assert version_aware in routing
    assert version_aware in _collect_integration_cases(
        "harness_latest and codex and managed_fixture"
    )
    assert (
        "test_ug_smart_routing_hooks.py::"
        "test_smart_router_managed_default_routes_supported_codex_at_launch"
    ) in routing


def test_managed_smart_runs_both_of_its_balanced_shards_at_once():
    jobs = _integration_jobs()
    job = jobs["managed-smart"]
    # Both shards run concurrently, which requires managed-workspace GPT-6 Sol/Luna
    # ITPM of at least 1M: the lane's replayed Sol peak is 383k tokens per 60 s
    # on one runner, so two shards need about 766k.
    assert "max-parallel:" not in job
    assert "fail-fast: false" in job
    assert "concurrency:" not in job
    assert not re.search(r"(?m)^    needs:", job)
    assert "continue-on-error:" not in job
    assert "steps: *managed-steps" in job
    # Each shard still builds and validates its own model ledger against the
    # desktop lane's models, so the lanes' model sets stay disjoint.
    assert "UG_MODEL_LEDGER: smart" in job
    assert "LIVE_SHARD_LANE: managed-smart" in job
    for gate in ("cujs", "live-shard-times"):
        needs = re.search(r"(?m)^    needs: \[([^\]]+)\]$", jobs[gate]).group(1)
        assert "managed-smart" in {name.strip() for name in needs.split(",")}


WORKFLOW = Path(__file__).parent.parent / ".github/workflows/integration.yml"
ADVISORY_WORKFLOW = Path(__file__).parent.parent / ".github/workflows/integration-advisory.yml"
LIVE_STEPS = Path(__file__).parent.parent / ".github/actions/live-steps/action.yml"
# The text every live lane uses to run the shared steps, loaded from the workflow revision.
LIVE_STEPS_USE = "- uses: ./.ug-ci-trusted/.github/actions/live-steps"
# The Claude Smart Router toggle journeys that keep the advisory marker: their
# first-attempt pass rates sit below the required lanes' standard.
CLAUDE_TOGGLE_TESTS = (
    "test_smart_router_routes_claude_subagent_at_launch",
    "test_smart_router_skill_turns_claude_subagent_routing_off",
    "test_smart_router_skill_turns_claude_subagent_routing_back_on",
)


def _jobs(path):
    """Every job id and body of one workflow file."""
    source = (Path(__file__).parent.parent / ".github/workflows" / path).read_text()
    body = source.split("\njobs:\n", 1)[1]
    return dict(re.findall(r"(?ms)^  ([a-z0-9-]+):\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)", body))


def _integration_jobs():
    return _jobs("integration.yml")


def _cowork_jobs():
    return _jobs("cowork.yml")


def _job_of(workflow_text, job_id):
    """One job's body, from its id line to the next top-level job key."""
    part = workflow_text.split(f"\n  {job_id}:\n", 1)[1]
    return re.split(r"(?m)^  [a-z0-9-]+:$", part, maxsplit=1)[0]


def _cowork_input_default(name):
    """The parsed JSON default of one of cowork.yml's leg-matrix inputs."""
    match = re.search(
        rf"(?m)^      {name}:\n(?:        .+\n)*?        default: (.+)$", _workflow("cowork.yml")
    )
    assert match is not None, name
    return json.loads(match.group(1).strip("'"))


def _advisory_jobs():
    return _jobs("integration-advisory.yml")


def _job_key(job, key):
    """A job-level field like `needs` or `if`, or None when the job omits it."""
    match = re.search(rf"(?m)^    {key}: (.+)$", job)
    return match.group(1) if match else None


def _cujs_needs():
    """The lane ids the "All integration tests" aggregator waits on."""
    needs = re.search(r"(?m)^    needs: \[([^\]]+)\]$", _integration_jobs()["cujs"])
    assert needs is not None
    return {name.strip() for name in needs.group(1).split(",")}


def _job_text(name):
    """Return the job definition from whichever integration workflow holds it."""
    for jobs in (_integration_jobs(), _advisory_jobs()):
        if name in jobs:
            return jobs[name]
    raise AssertionError(f"no integration job named {name}")


def _workflow_job(name, next_name):
    workflow = WORKFLOW.read_text()
    return workflow.split(f"\n  {name}:\n", 1)[1].split(f"\n  {next_name}:\n", 1)[0]


def _ci_marker_expression(job, agent, *, smart_routing=False):
    marker = re.search(r"(?m)^      TEST_MARKER: (.+)$", job) or re.search(r'-- -m "([^"]+)"', job)
    assert marker is not None
    expression = (
        marker.group(1)
        .replace("${{ matrix.agent }}", agent)
        .replace("$AGENT", agent)
        .replace(
            "${{ matrix.smart_routing && 'codex_smart_routing' || 'not codex_smart_routing' }}",
            "codex_smart_routing" if smart_routing else "not codex_smart_routing",
        )
    )
    # Derive the effective marker from the runner's own rule, so the collection
    # cannot drift from the runtime composition.
    return select_marker(expression)


def test_codex_desktop_macos_ci_is_blocking_and_installs_a_pinned_app():
    jobs = _integration_jobs()
    job = jobs["codex-desktop-macos"]
    needs = re.search(r"(?m)^    needs: \[([^\]]+)\]$", jobs["cujs"])
    assert needs is not None
    assert "codex-desktop-macos" in {name.strip() for name in needs.group(1).split(",")}
    assert "runs-on: macos-latest" in job
    assert "continue-on-error:" not in job
    assert re.search(r"(?m)^      CHATGPT_APP_SHA256: [0-9a-f]{64}$", job)
    assert "codex-app-prod/ChatGPT-darwin-arm64-${CHATGPT_APP_VERSION}.zip" in job
    assert "shasum -a 256 -c" in job
    assert "--desktop-app" in job
    assert _collect_integration_cases(_ci_marker_expression(job, "codex")) == {
        "test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_completes_a_gateway_turn",
        "test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_skill_calls_mcp",
    }
    assert "codex-routing-macos" in needs.group(1).split(", ")
    assert _collect_integration_cases(
        _ci_marker_expression(jobs["codex-routing-macos"], "codex")
    ) == {
        "test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_routes_a_completed_subagent",
        "test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_personal_opt_in_routes_a_completed_subagent",
    }


def test_codex_desktop_windows_ci_is_blocking_and_installs_a_pinned_app():
    jobs = _integration_jobs()
    job = jobs["codex-desktop-windows"]
    needs = re.search(r"(?m)^    needs: \[([^\]]+)\]$", jobs["cujs"])
    assert needs is not None
    assert "codex-desktop-windows" in {name.strip() for name in needs.group(1).split(",")}
    assert "runs-on: windows-latest" in job
    assert "continue-on-error:" not in job
    assert re.search(r"(?m)^      CHATGPT_APP_VERSION: \d+\.\d+\.\d+\.\d+$", job)
    assert re.search(r"(?m)^      CHATGPT_APP_SHA256: [0-9a-f]{64}$", job)
    assert "codex-app-prod/releases/$env:CHATGPT_APP_VERSION/ChatGPT-x64.msix" in job
    assert "-ne $env:CHATGPT_APP_SHA256" in job
    assert "--desktop-app" in job
    assert _collect_integration_cases(_ci_marker_expression(job, "codex")) == {
        "test_ug_codex_desktop_windows.py::test_ug_codex_desktop_windows_completes_a_gateway_turn",
        "test_ug_codex_desktop_windows.py::test_ug_codex_desktop_windows_skill_calls_mcp",
    }
    assert "codex-routing-windows" in needs.group(1).split(", ")
    assert _collect_integration_cases(
        _ci_marker_expression(jobs["codex-routing-windows"], "codex")
    ) == {
        "test_ug_codex_desktop_windows.py::test_ug_codex_desktop_windows_routes_a_completed_subagent",
        "test_ug_codex_desktop_windows.py::test_ug_codex_desktop_windows_personal_opt_in_routes_a_completed_subagent",
    }


def test_latest_harness_runs_the_newest_signed_chatgpt_app():
    workflow = _workflow("harness-latest.yml")
    entry = re.search(
        r"(?m)^          - suite: desktop\n            runner: (.+)\n            managed: true\n"
        r"            marker: (.+)$",
        workflow,
    )
    assert entry is not None
    assert entry.group(1) == "macos-latest"
    assert "codex-app-prod/appcast.xml" in workflow
    # No hash exists for an unseen build, so Apple's signature checks stand in for it.
    assert "codesign --verify --deep --strict /Applications/ChatGPT.app" in workflow
    assert "spctl --assess --type execute /Applications/ChatGPT.app" in workflow
    assert re.search(r"(?m)^          OPENAI_TEAM_ID: [A-Z0-9]{10}$", workflow)
    assert '"TeamIdentifier=$OPENAI_TEAM_ID"' in workflow
    assert "${{ matrix.suite == 'desktop' && '--desktop-app' || '' }}" in workflow
    assert _collect_integration_cases(entry.group(2)) == {
        "test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_completes_a_gateway_turn",
        "test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_personal_opt_in_routes_a_completed_subagent",
        "test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_routes_a_completed_subagent",
        "test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_skill_calls_mcp",
    }


def test_advisory_cases_stay_in_the_scheduled_advisory_workflow():
    # The Claude Smart Router toggle journeys still fail too often to gate merges,
    # so they keep the advisory marker: the required workflow deselects the
    # marker in one place, and only the six-hourly advisory workflow selects it.
    marked = []
    for path in (Path(__file__).parent / "integration").glob("test_*.py"):
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, ast.FunctionDef) and "advisory" in _markers(node.decorator_list):
                marked.append((path.name, node.name))
    assert marked == [("test_ug_smart_routing_hooks.py", name) for name in CLAUDE_TOGGLE_TESTS]
    ini = (Path(__file__).parent / "integration/pytest.ini").read_text()
    assert "advisory" in ini
    # One central exclusion with no flag to set: the runner composes
    # "and not advisory" into every -m expression that does not name the marker
    # (tests/test_integration_runner.py proves the composition); no required
    # selector names it (test_no_pr_triggered_workflow_selects_the_flaky_tail
    # scans every PR-reachable workflow for exactly that).
    # Every lane that selects cases with -m goes through the runner, so none can
    # bypass the exclusion; the only direct pytest invocation runs CUJ files by
    # path, which never carry the marker.
    for name, job in _integration_jobs().items():
        if "-- -m" not in job:
            continue
        assert "run_integration.py" in job or LIVE_STEPS_USE in job, name
    lane = _advisory_jobs()["claude-smart-router-toggles"]
    assert "TEST_MARKER: live and claude and advisory" in lane
    assert "os: [ubuntu-22.04, windows-latest]" in lane
    assert "needs: workspace" in lane
    # The lane selects exactly the quarantined cases; nothing else selects them.
    assert _collect_integration_cases(_ci_marker_expression(lane, "claude")) == {
        f"test_ug_smart_routing_hooks.py::{toggle}[{variant}]"
        for toggle in CLAUDE_TOGGLE_TESTS
        for variant in ("subagent_orch_v0", "managed-default")
    }

    # The required lanes stay blocking.
    diagnostic_steps = {
        "Record staging model usage",
        "Inspect staging provider rate limits",
        "Record staging Desktop model usage",
    }
    jobs = _integration_jobs()
    for name in ("smoke", "full", "managed"):
        assert not re.search(r"(?m)^    continue-on-error:", jobs[name])
        for step in re.split(r"(?m)^      - ", jobs[name])[1:]:
            if "continue-on-error:" in step:
                assert step.splitlines()[0].removeprefix("name: ") in diagnostic_steps


@functools.cache
def _collect_integration_cases(expression):
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--confcutdir=tests/integration",
            "tests/integration",
            "--collect-only",
            "-q",
            "-m",
            expression,
        ],
        cwd=WORKFLOW.parent.parent.parent,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    cases = {line for line in result.stdout.splitlines() if line.startswith("test_")}
    assert cases, result.stdout
    return frozenset(cases)


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_live_ci_lanes_together_cover_every_blocking_live_case(agent):
    if agent == "codex":
        workflow = WORKFLOW.read_text()
        assert re.search(r"codex_version:\n\s+description: [^\n]+\n\s+default: 0\.156\.0", workflow)
        assert "  CODEX_VERSION: ${{ inputs.codex_version || '0.156.0' }}" in workflow
    jobs = _integration_jobs()
    selected = []
    for name in ("smoke", "full"):
        selected.append(_collect_integration_cases(_ci_marker_expression(jobs[name], agent)))
    smoke, full = selected
    if agent == "codex":
        routing = _collect_integration_cases(
            _ci_marker_expression(jobs["full"], agent, smart_routing=True)
        )
        managed_routing = _collect_integration_cases(
            _ci_marker_expression(jobs["managed-smart"], agent)
        )
        assert not (smoke | full) & routing
        equals_model_case = (
            "test_ug_codex_v2_routing.py::"
            "test_ug_codex_native_v2_plain_assignment_routing[managed-equals]"
        )
        assert equals_model_case not in routing
        assert equals_model_case in managed_routing
        for model_option in ("saved", "split"):
            assert (
                "test_ug_codex_v2_routing.py::test_ug_codex_native_v2_plain_assignment_routing"
                f"[{model_option}]" in routing
            )
        assert any("::test_smart_routing_codex_route_subagent_hook[" in case for case in full)
        assert (
            "CODEX_VERSION: ${{ matrix.smart_routing && '0.171.0' || "
            "inputs.codex_version || '0.156.0' }}"
        ) in jobs["full"]
        assert "matrix.smart_routing && '-smart-routing' || ''" in jobs["full"]
        assert "CODEX_VERSION: '0.171.0'" in jobs["managed-smart"]
        assert "CODEX_VERSION: ${{ inputs.codex_version || '0.156.0' }}" in jobs["managed"]
        for platform in ("ubuntu-22.04", "windows-latest"):
            assert (
                f"- os: {platform}\n            agent: codex\n            smart_routing: true"
                in jobs["full"]
            )
        assert "AGENT: codex" in jobs["managed-smart"]
        full |= routing
        relay = _collect_integration_cases(_ci_marker_expression(jobs["codex-relay"], agent))
        assert relay == {
            "test_ug_codex_relayed.py::test_ug_codex_relayed_completes_inference_through_the_relay"
        }
        assert not (smoke | full) & relay
        full |= relay
    # Full skips smoke cases only because smoke runs them on the same OS matrix.
    assert "os: [ubuntu-22.04, windows-latest]" in jobs["smoke"]
    for platform in ("ubuntu-22.04", "windows-latest"):
        for lane_agent in ("claude", "codex"):
            assert f"- os: {platform}\n            agent: {lane_agent}" in jobs["full"]
    assert not smoke & full
    selected = smoke | full
    if agent == "claude":
        relay = _collect_integration_cases("claude_relay")
        assert relay <= full
        assert not relay & _collect_integration_cases(_ci_marker_expression(jobs["managed"], agent))
        staging = _collect_integration_cases(
            f"({_ci_marker_expression(jobs['anthropic-mps'], agent)}) and live"
        )
        assert not selected & staging
        selected |= staging
    assert selected == _collect_integration_cases(f"live and {agent} and not advisory")


def test_codex_relay_ci_uses_allowlisted_runner_and_blocks_gate():
    jobs = _integration_jobs()
    relay = jobs["codex-relay"]
    assert "group: databricks-protected-runner-group" in relay
    assert "labels: linux-ubuntu-latest" in relay
    assert "CODEX_ACCESS_TOKEN: ${{ secrets.CODEX_OAUTH_TOKEN }}" in relay
    assert "CODEX_ACCESS_TOKEN" not in jobs["full"]
    assert "PACKAGE_INDEX: https://pypi-proxy.cloud.databricks.com/simple" in relay
    assert "NPM_REGISTRY: https://npm-proxy.cloud.databricks.com" in relay
    assert LIVE_STEPS_USE in relay and "- *budget-check" in relay
    assert "continue-on-error:" not in relay
    needs = re.search(r"(?m)^    needs: \[([^\]]+)\]$", jobs["cujs"])
    assert needs is not None
    assert "codex-relay" in {name.strip() for name in needs.group(1).split(",")}


def test_copilot_seat_ci_is_its_own_non_blocking_lane(monkeypatch):
    monkeypatch.setenv("UG_INTEGRATION_AGENTS", "copilot")
    jobs = _integration_jobs()
    seat = jobs["copilot-seat"]
    assert "COPILOT_SEAT_GITHUB_TOKEN: ${{ secrets.COPILOT_SEAT_GITHUB_TOKEN }}" in seat
    # Other jobs may clear the token before their budget steps, but only the seat lane reads it.
    assert not [
        name for name in jobs if name != "copilot-seat" and "secrets.COPILOT_SEAT" in jobs[name]
    ]
    assert "continue-on-error: true" in seat
    assert LIVE_STEPS_USE in seat
    seat_cases = _collect_integration_cases(_ci_marker_expression(seat, "copilot"))
    assert seat_cases == {
        "test_ug_copilot_seat_relay.py::test_ug_copilot_seat_relay_headless_task",
        "test_ug_copilot_vscode_seat_relay.py::"
        "test_ug_configure_routes_vscode_copilot_through_the_seat_relay",
    }
    copilot_cases = _collect_integration_cases(_ci_marker_expression(jobs["copilot"], "copilot"))
    assert not copilot_cases & seat_cases
    needs = re.search(r"(?m)^    needs: \[([^\]]+)\]$", jobs["cujs"])
    assert needs is not None
    assert "copilot-seat" not in {name.strip() for name in needs.group(1).split(",")}


def test_copilot_app_ci_is_its_own_non_blocking_desktop_lane(monkeypatch):
    monkeypatch.setenv("UG_INTEGRATION_AGENTS", "copilot")
    jobs = _integration_jobs()
    app = jobs["copilot-app"]
    assert "COPILOT_APP_LOGIN: ${{ secrets.COPILOT_APP_LOGIN }}" in app
    # Other jobs may clear the login before their budget steps, but only the app lane reads it.
    assert not [
        name for name in jobs if name != "copilot-app" and "secrets.COPILOT_APP" in jobs[name]
    ]
    assert "continue-on-error: true" in app
    assert "DESKTOP_APP: 'true'" in app
    root = WORKFLOW.parent.parent.parent
    driver = (root / "tests/integration/utils/copilot_app.py").read_text()
    runner = (root / "scripts/run_integration.py").read_text()
    for os_name, name in (("macos-latest", "MACOS"), ("windows-latest", "WINDOWS")):
        asset = re.search(rf'(?m)^{name}_ASSET = "([^"]+)"$', driver)
        assert asset, name
        assert f"          - os: {os_name}\n            app_asset: {asset.group(1)}\n" in app
    # Each run tests the latest release, verified against the digest GitHub publishes for it.
    setup = (root / ".github/actions/setup-copilot-app/action.yml").read_text()
    assert "uses: ./.ug-ci-trusted/.github/actions/setup-copilot-app" in app
    assert "gh api repos/github/app/releases/latest" in setup
    assert '"$digest" =~ ^sha256:[0-9a-f]{64}$' in setup
    assert "key: copilot-app-${{ steps.app.outputs.sha256 }}" in setup
    assert "Download the GitHub Copilot app release" in setup
    for line in (
        "UG_INTEGRATION_COPILOT_APP_CACHE: ${{ runner.temp }}/copilot-app",
        "UG_INTEGRATION_COPILOT_APP_VERSION: ${{ steps.app.outputs.version }}",
        "UG_INTEGRATION_COPILOT_APP_SHA256: ${{ steps.app.outputs.sha256 }}",
        "UG_INTEGRATION_COPILOT_APP_REPLACE: '1'",
    ):
        assert line in app, line
        assert f'"{line.split(":")[0]}",' in runner, line
    assert LIVE_STEPS_USE in app
    live_steps = LIVE_STEPS.read_text()
    assert (
        'if [[ "${DESKTOP_APP:-}" == true ]]; then\n          args+=(--desktop-app)' in live_steps
    )
    app_cases = _collect_integration_cases(_ci_marker_expression(app, "copilot"))
    assert app_cases == {
        "test_ug_copilot_app.py::test_ug_configure_copilot_app_adds_databricks_models"
    }
    for name in ("copilot", "copilot-seat"):
        lane = _collect_integration_cases(_ci_marker_expression(jobs[name], "copilot"))
        assert not lane & app_cases, name
    needs = re.search(r"(?m)^    needs: \[([^\]]+)\]$", jobs["cujs"])
    assert needs is not None
    assert "copilot-app" not in {name.strip() for name in needs.group(1).split(",")}


def test_anthropic_mps_ci_uses_staging_service_principal_and_preserves_coverage(monkeypatch):
    monkeypatch.setenv("UG_INTEGRATION_AGENTS", "claude,codex,copilot")
    jobs = _integration_jobs()
    # The Claude legs and the Copilot legs are separate jobs, so neither
    # instantiates the other agent's skipped twins.
    job = jobs["anthropic-mps"]
    copilot = jobs["anthropic-mps-copilot"]
    for lane in (job, copilot):
        assert not re.search(r"(?m)^    needs:", lane)
        assert (
            "UCODE_TEST_WORKSPACE: https://dbc-1bb9e8f5-bf3a.staging.cloud.databricks.com" in lane
        )
        assert "DATABRICKS_CLIENT_ID: 39206fba-a07b-4954-b8f9-4a1c9c069bba" in lane
        assert "DATABRICKS_CLIENT_SECRET: ${{ secrets.UG_ANTHROPIC_MPS_CLIENT_SECRET }}" in lane
        assert "DATABRICKS_BEARER:" not in lane
        assert "fail-fast: false" in lane
        assert "group: databricks-protected-runner-group" in lane
        assert (
            "labels: ${{ matrix.os == 'windows-latest' && 'windows-server-latest' "
            "|| 'linux-ubuntu-latest' }}"
        ) in lane
        assert "PACKAGE_INDEX: https://pypi-proxy.cloud.databricks.com/simple" in lane
        assert "NPM_REGISTRY: https://npm-proxy.cloud.databricks.com" in lane
        assert LIVE_STEPS_USE in lane and "- *budget-check" in lane
        assert not re.search(r"(?m)^    continue-on-error:", lane)
    # Claude shards balance across three Windows runners; Copilot runs one leg per OS.
    assert "timeout-minutes: ${{ matrix.os == 'windows-latest' && 30 || 40 }}" in job
    assert 'shard: "1/3"' in job and 'shard: "3/3"' in job
    assert "Install Claude Desktop" not in job
    assert "timeout-minutes: 30" in copilot
    assert "os: [ubuntu-22.04, windows-latest]" in copilot
    assert "TEST_MARKER: anthropic_mps and copilot" in copilot
    selected = set()
    for lane, agent in ((job, "claude"), (copilot, "copilot")):
        cases = _collect_integration_cases(_ci_marker_expression(lane, agent))
        assert not selected & cases
        selected |= cases
    assert selected == _collect_integration_cases("anthropic_mps and not advisory")
    assert LIVE_STEPS_USE in jobs["smoke"]
    assert '--npm-registry "$NPM_REGISTRY"' in LIVE_STEPS.read_text()
    for job_name, agent in (
        ("full", "claude"),
        ("managed", "claude"),
        ("copilot", "copilot"),
    ):
        assert not selected & _collect_integration_cases(
            _ci_marker_expression(_job_text(job_name), agent)
        )
    assert {"anthropic-mps", "anthropic-mps-copilot"} <= _cujs_needs()


def test_staging_usage_and_provider_quota_are_collected_without_inference():
    jobs = _integration_jobs()
    staging = jobs["anthropic-mps"]
    assert "UG_MODEL_LEDGER: staging" in staging
    assert LIVE_STEPS_USE in staging
    assert "UG_MODEL_LEDGER:" not in _integration_jobs()["anthropic-mps-copilot"]
    steps = LIVE_STEPS.read_text()
    assert "name: Record staging model usage" in steps
    assert "--lane staging" in steps
    desktop = _cowork_jobs()["cowork-inference-staging"]
    assert "name: Inspect staging provider rate limits" in desktop
    assert "scripts/managed_quota_diagnostics.py --provider-only" in desktop
    assert "name: Record staging Desktop model usage" in desktop
    assert "--lane staging-desktop" in desktop
    assert "configuration.json" in desktop
    assert desktop.index("name: Record staging Desktop model usage") < desktop.index(
        "name: Upload Cowork evidence"
    )


def test_staging_windows_node_toolcache_is_restored_before_setup():
    jobs = _integration_jobs()
    staging = jobs["anthropic-mps"]
    assert (
        "UG_CACHE_PINNED_NODE: ${{ inputs.ref == '' && matrix.os == 'windows-latest' }}" in staging
    )
    assert "UG_CACHE_PINNED_NODE:" not in _integration_jobs()["anthropic-mps-copilot"]
    assert LIVE_STEPS_USE in staging
    live_steps = LIVE_STEPS.read_text()
    restore = live_steps.index("name: Restore pinned Node toolcache")
    setup = live_steps.index("node: 'true'", restore)
    save = live_steps.index("name: Save pinned Node toolcache", setup)
    assert restore < setup < save
    segment = live_steps[restore:save]
    assert "node-version: 22.19.0" in segment
    assert "actions/cache/restore@" in segment
    assert "if: ${{ env.UG_CACHE_PINNED_NODE == 'true' }}" in segment
    assert live_steps.count("path: ${{ runner.tool_cache }}/node/22.19.0") == 2
    assert live_steps.count("key: node-toolcache-${{ runner.os }}-${{ runner.arch }}-22.19.0") == 2
    assert "actions/cache/save@" in live_steps[save:]
    assert "steps.node-toolcache.outputs.cache-hit != 'true'" in live_steps[save:]


def test_anthropic_mps_fixtures_use_the_same_service():
    from scripts.run_integration import arguments
    from tests.integration.utils.constants import MANAGED_CLAUDE_PROVIDER_SERVICE

    expected = "main.ucode.dont_delete_ci_company_anthropic_mps"
    args = arguments(["--claude-version", "2.1.290", "--installation-only"], environment={})
    assert args.claude_provider == MANAGED_CLAUDE_PROVIDER_SERVICE == expected
    for name in ("claude_mps", "claude_mps_defaults"):
        config = json.loads(
            (Path(__file__).parent / "fixtures" / "managed_config" / f"{name}.json").read_text()
        )
        assert config["enabled_agents"][0]["config"]["models"]["model_provider_service"] == expected


def test_smoke_and_full_journeys_run_every_agent_and_os_in_parallel():
    jobs = _integration_jobs()
    assert "concurrency:" not in jobs["smoke"]
    assert "concurrency:" not in jobs["full"]
    assert "max-parallel:" not in jobs["full"]
    assert "needs: workspace" in jobs["full"]
    assert "not smoke" in _ci_marker_expression(jobs["full"], "claude")
    assert "not smoke" in _ci_marker_expression(jobs["full"], "codex")
    assert "UCODE_TEST_WORKSPACE: ${{ secrets.UCODE_TEST_WORKSPACE }}" in jobs["full"]
    assert "DATABRICKS_BEARER: ${{ secrets.DATABRICKS_BEARER }}" in jobs["full"]
    assert "E2E_ADMIN_SP_CLIENT_ID" not in jobs["full"]


def test_full_codex_windows_runs_all_its_balanced_shards_at_once():
    jobs = _integration_jobs()
    job = jobs["full-codex-windows"]
    # All three shards run concurrently, which needs managed-workspace GPT-6 Sol/Luna
    # ITPM >= 1M (replayed 3-shard Luna peak: 492,113 tokens per 60 s).
    assert "max-parallel: 3" in job
    assert "fail-fast: false" in job
    assert "concurrency:" not in job
    assert "needs: workspace" in job
    assert "continue-on-error:" not in job
    assert LIVE_STEPS_USE in job
    assert _ci_marker_expression(job, "codex") == _ci_marker_expression(jobs["full"], "codex")
    full_legs = jobs["full"].split("          - os: ")[1:]
    windows_codex = [
        leg for leg in full_legs if leg.startswith("windows-latest\n            agent: codex\n")
    ]
    assert len(windows_codex) == 1
    assert windows_codex[0].startswith(
        "windows-latest\n            agent: codex\n            smart_routing: true\n"
    )
    for gate in ("cujs", "live-shard-times"):
        needs = re.search(r"(?m)^    needs: \[([^\]]+)\]$", jobs[gate]).group(1)
        assert "full-codex-windows" in {name.strip() for name in needs.split(",")}


def test_full_claude_lane_includes_both_desktop_journeys():
    full = _integration_jobs()["full"]
    cases = _collect_integration_cases(_ci_marker_expression(full, "claude"))
    assert {
        "test_ug_configure_claude_desktop.py::test_ug_configure_claude_desktop_profile_lifecycle",
        "test_ug_configure_claude_desktop.py::test_ug_configure_claude_desktop_subscription_relay",
    } <= cases
    for platform in ("ubuntu-22.04", "windows-latest"):
        assert f"- os: {platform}\n            agent: claude" in full
    assert "CLAUDE_CODE_OAUTH_TOKEN: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}" in full


@pytest.mark.parametrize(
    ("job_name", "agent", "smart_routing", "retained_test"),
    [
        ("smoke", "claude", False, "test_ug_claude_headless_prompt_argument"),
        ("smoke", "codex", False, "test_ug_codex_headless_prompt_argument"),
        ("full", "claude", False, "test_smart_routing_claude_route_subagent_hook"),
        ("full", "codex", False, "test_smart_routing_codex_route_subagent_hook"),
        ("full", "codex", True, "test_smart_router_skill_turns_codex_subagent_routing_back_on"),
        ("managed", "claude", False, "test_ug_configure_managed_claude"),
        ("managed", "codex", False, "test_ug_configure_managed_codex"),
        (
            "managed-smart",
            "codex",
            True,
            "test_smart_router_skill_turns_codex_subagent_routing_back_on",
        ),
    ],
)
def test_required_lane_selectors_preserve_coverage(job_name, agent, smart_routing, retained_test):
    job = _job_text(job_name)
    # Required lanes get the runner's central advisory exclusion.
    cases = _collect_integration_cases(
        _ci_marker_expression(job, agent, smart_routing=smart_routing)
    )
    assert any(f"::{retained_test}" in case for case in cases), cases
    assert not any(f"::{toggle}[" in case for case in cases for toggle in CLAUDE_TOGGLE_TESTS)


def _discover_cujs(root, output):
    plan = _workflow_job("dedicated-cuj-plan", "dedicated-cuj")
    script = textwrap.dedent(plan.split("        run: |\n", 1)[1].split("\n      - ", 1)[0])
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=root,
        env={"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode:
        return None, result.stderr
    return json.loads(output.read_text().removeprefix("cujs=")), result.stderr


def test_dedicated_cuj_ci_runs_each_discovered_file_on_its_own_runner():
    job = _workflow_job("dedicated-cuj", "cujs")

    assert "docs.google.com/document/d/1WKd1fdWD0Y4tAV1H9Si-SGx2UZFL7iZ2S3HtBjidmS0" in job
    assert "name: E2E CUJs · ${{ matrix.name }}" in job
    assert "fail-fast: false" in job
    assert "include: ${{ fromJSON(needs.dedicated-cuj-plan.outputs.cujs) }}" in job
    assert 'pytest --confcutdir=tests/e2e_cuj "tests/e2e_cuj/${{ matrix.test }}"' in job
    assert 'UV_HTTP_TIMEOUT: "120"' in job and 'UV_HTTP_RETRIES: "6"' in job
    assert '"@github/copilot@$COPILOT_VERSION"' in job
    assert (
        "CODEX_VERSION: ${{ (matrix.test == 'test_cuj4_smart_routing.py' || "
        "matrix.test == 'test_cuj7_model_discovery.py' || "
        "matrix.test == 'test_cuj9_model_sources.py') && '0.171.0' || "
        "inputs.codex_version || '0.156.0' }}"
    ) in job
    for secret in (
        "MDM_E2E_PROVISION_CLIENT_ID",
        "MDM_E2E_PROVISION_CLIENT_SECRET",
        "MDM_E2E_CALLER_CLIENT_ID",
        "MDM_E2E_CALLER_CLIENT_SECRET",
    ):
        gated = (
            f"{secret}: ${{{{ (matrix.test == 'test_cuj10_overrides.py' || "
            f"matrix.test == 'test_cuj12_mdm_provisioning.py') && secrets.{secret} || '' }}}}"
        )
        assert gated in job
        assert gated in _workflow("scheduled-flaky-tests.yml")
        assert secret not in _workflow("harness-latest.yml")
    assert (
        "UG_REF: ${{ matrix.test == 'test_cuj12_mdm_provisioning.py' && "
        "(inputs.ref || github.sha) || '' }}"
    ) in job
    scheduled_cuj = (
        _workflow("scheduled-flaky-tests.yml")
        .split("\n  flaky-cuj:\n", 1)[1]
        .split("\n  flaky-unrouted:\n", 1)[0]
    )
    assert (
        "UG_REF: ${{ matrix.test == 'test_cuj12_mdm_provisioning.py' && github.sha || '' }}"
        in scheduled_cuj
    )


def test_latest_harness_cuj_installs_all_source_contract_prerequisites():
    workflow = _workflow("harness-latest.yml")
    step = workflow.split("      - name: Install ug and latest agent CLIs for opted-in CUJs\n", 1)[
        1
    ]
    script = textwrap.dedent(step.split("        run: |\n", 1)[1].split("\n      - ", 1)[0])
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run(
        [bash, "-e", "-c", 'uv() { :; }\nnpm() { printf "%s\\n" "$@"; }\n' + script],
        env={**os.environ, "CLAUDE_VERSION": "1", "CODEX_VERSION": "2", "COPILOT_VERSION": "3"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "install",
        "-g",
        "@anthropic-ai/claude-code@1",
        "@openai/codex@2",
        "@github/copilot@3",
    ]


def test_latest_harness_is_scheduled_and_opt_in():
    workflow = _workflow("harness-latest.yml")
    trigger = workflow.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]
    assert "cron: '0 22 * * 1-5'" in trigger
    assert "workflow_dispatch:" in trigger
    assert "pull_request" not in trigger and "push:" not in trigger
    assert "harness-latest" not in _integration_jobs()

    for package in ("@anthropic-ai/claude-code", "@openai/codex"):
        assert f"npm view {package}@latest version" in workflow
    assert "-m harness_latest" in workflow
    assert "harness_latest and not managed_fixture" in workflow
    # The managed suite names `advisory` so the quarantined Smart Router toggles
    # stay in the latest-agent run.
    assert "harness_latest and (managed_fixture or advisory)" in workflow
    assert '-m "$TEST_MARKER"' in workflow
    assert "-k " not in workflow
    assert "continue-on-error:" not in workflow


SLACK_NOTIFY = Path(__file__).parent.parent / ".github/scripts/slack-notify/notify.py"


def _assert_slack_notify_wiring(notify):
    assert "actions: read" in notify and "contents: read" in notify
    assert "sparse-checkout: .github/scripts/slack-notify/notify.py" in notify
    assert "secrets.SLACK_WEBHOOK_UG_CODING_AGENTS_POD" in notify
    assert "run: python3 .github/scripts/slack-notify/notify.py" in notify


def test_terminal_bench_runs_twice_daily_and_notifies_slack():
    workflow = _workflow("terminal-bench.yml")
    assert "cron: '0 7,19 * * *'" in workflow
    notify = workflow.split("\n  notify:\n", 1)[1]
    assert "needs: [harbor, native]" in notify
    assert "if: ${{ !cancelled() }}" in notify
    assert "NOTIFY_NAME: Terminal Bench" in notify
    assert (
        "NOTIFY_RESULT: ${{ contains(needs.*.result, 'failure') && 'failure' || 'success' }}"
        in notify
    )
    _assert_slack_notify_wiring(notify)


@pytest.mark.parametrize(
    ("result", "claude_version", "job_conclusion", "api_error", "slack_error"),
    [
        ("success", "2.1.290", "success", False, False),
        ("failure", "2.1.290", "failure", False, False),
        ("failure", "2.1.290", "timed_out", False, False),
        ("skipped", "", "failure", False, False),
        ("failure", "2.1.290", "failure", True, False),
        ("success", "2.1.290", "success", False, True),
    ],
)
def test_latest_harness_slack_notification(
    monkeypatch, capsys, result, claude_version, job_conclusion, api_error, slack_error
):
    workflow = _workflow("harness-latest.yml")
    resolver, harness = workflow.split("\n  harness-latest:\n", 1)
    harness, notify = harness.split("\n  notify:\n", 1)
    assert "outputs:" in resolver
    assert "needs: resolve-versions" in harness
    for agent in ("claude", "codex"):
        assert f"needs.resolve-versions.outputs.{agent}" in harness
    assert "needs: [resolve-versions, harness-latest]" in notify
    assert "always()" in notify
    assert "needs.harness-latest.result == 'success'" in notify
    assert "needs.harness-latest.result == 'failure'" in notify
    assert "needs.resolve-versions.result == 'failure'" in notify
    assert "NOTIFY_NAME: Latest harness test" in notify
    assert "NOTIFY_RESULT: ${{ needs.harness-latest.result }}" in notify
    _assert_slack_notify_wiring(notify)

    env = {
        "NOTIFY_NAME": "Latest harness test",
        "NOTIFY_RESULT": result,
        "CLAUDE_VERSION": claude_version,
        "CODEX_VERSION": "0.156.0",
        "GITHUB_REPOSITORY": "databricks/unity-gateway",
        "GITHUB_RUN_ID": "123",
        "GITHUB_API_URL": "https://api.github.com",
        "GITHUB_SERVER_URL": "https://github.com",
        "GH_TOKEN": "test-token",
        "SLACK_WEBHOOK": "https://example.invalid/slack",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    job_url = "https://github.com/databricks/unity-gateway/actions/runs/123/job/456"
    posted = []

    def urlopen(request, timeout):
        assert timeout == 30
        if request.full_url == env["SLACK_WEBHOOK"]:
            assert request.method == "POST"
            assert request.get_header("Content-type") == "application/json"
            if slack_error:
                raise urllib.error.URLError("Slack unavailable")
            posted.append(json.loads(request.data))
            return io.BytesIO(b"ok")
        assert request.full_url == (
            "https://api.github.com/repos/databricks/unity-gateway/actions/runs/123/jobs"
            "?filter=latest&per_page=100"
        )
        assert request.get_header("Authorization") == "Bearer test-token"
        if api_error:
            raise urllib.error.URLError("GitHub unavailable")
        jobs = [
            {"conclusion": "success", "html_url": "other-job"},
            {"conclusion": job_conclusion, "html_url": job_url},
        ]
        return io.BytesIO(json.dumps({"jobs": jobs}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    if slack_error:
        with pytest.raises(urllib.error.URLError, match="Slack unavailable"):
            runpy.run_path(str(SLACK_NOTIFY), run_name="__main__")
        assert not posted
        return
    runpy.run_path(str(SLACK_NOTIFY), run_name="__main__")
    versions = f"Versions used: Claude Code {claude_version or 'unknown'}, Codex: 0.156.0"
    run_url = f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}/actions/runs/123"
    if result == "success":
        expected = f"✅ Latest harness test succeeded. {versions}. Link to run {run_url}"
    else:
        link = job_url if not api_error else run_url
        expected = (
            f"❌ ALERT! Latest harness test failed. {versions}. Link to failed job: {link} "
            "<@U09DPGC3DFY> <@U09EFHFRT24>"
        )
    assert posted == [{"text": expected}]
    assert expected in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="dedicated-cuj-plan runs on Linux")
def test_every_cuj_file_is_discovered_with_a_unique_check_name(tmp_path):
    root = Path(__file__).parent.parent
    entries, stderr = _discover_cujs(root, tmp_path / "github-output")

    assert entries is not None, stderr
    files = sorted(path.name for path in (root / "tests/e2e_cuj").glob("test_*.py"))
    assert sorted({entry["test"] for entry in entries}) == files
    assert len({entry["name"] for entry in entries}) == len(files), (
        f"Duplicate CUJ_NAME values: {[entry['name'] for entry in entries]}"
    )
    for entry in entries:
        number = re.fullmatch(r"test_cuj(\d+)_[a-z0-9_]+\.py", entry["test"])
        assert number, f"Name CUJ files test_cuj<N>_<topic>.py: {entry['test']}"
        assert entry["name"].startswith(f"CUJ {number.group(1)} · "), entry
    # A file recorded with several shards expands to that many matrix entries, 1/N through N/N.
    recorded = json.loads((root / "tests/live_test_times.json").read_text())
    for path in files:
        shards = recorded.get(f"cuj-{path}", {}).get("Linux", {}).get("shards", 1)
        legs = [entry for entry in entries if entry["test"] == path]
        assert len(legs) == shards
        for entry in legs:
            if shards > 1:
                index, _, total = entry["shard"].partition("/")
                assert (int(index), int(total)) == (legs.index(entry) + 1, shards)
                assert entry["shard_index"] == legs.index(entry) + 1
            else:
                assert "shard" not in entry and "shard_index" not in entry


@pytest.mark.skipif(sys.platform == "win32", reason="dedicated-cuj-plan runs on Linux")
def test_cuj_discovery_fails_for_a_file_without_a_check_name(tmp_path):
    cujs = tmp_path / "tests/e2e_cuj"
    cujs.mkdir(parents=True)
    (cujs / "test_cuj1_a.py").write_text('import os\n\nCUJ_NAME = "CUJ 1 · A"\n')
    (cujs / "test_cuj2_b.py").write_text("import os\n")

    entries, stderr = _discover_cujs(tmp_path, tmp_path / "github-output")

    assert entries is None
    assert "test_cuj2_b.py must define CUJ_NAME" in stderr


FORK_GUARD = (
    "github.event_name != 'pull_request' || "
    "github.event.pull_request.head.repo.full_name == github.repository"
)
# Fork PRs get no secrets or OIDC token, so jobs that need either must skip them.
# A job whose whole condition requires a manual dispatch never runs on a PR.
DISPATCH_ONLY = "github.event_name == 'workflow_dispatch' &&"
SKIPPED_ON_FORK_PRS = {
    "anthropic-mps",
    "anthropic-mps-copilot",
    "codex-relay",
    "cowork",
    "workspace",
    "smoke",
    "headless-windows",
    "full",
    "full-codex-windows",
    "opencode",
    "copilot",
    "copilot-seat",
    "copilot-app",
    "antigravity",
    "vscode",
    "managed",
    "managed-smart",
    "managed-opencode",
    "codex-desktop-macos",
    "codex-desktop-windows",
    "codex-routing-macos",
    "codex-routing-windows",
    "dedicated-cuj-plan",
    "dedicated-cuj",
    "live-shard-times",
    "cujs",
}


def _skips_fork_prs(jobs, name):
    job = jobs[name]
    condition = re.search(r"(?m)^    if: (.*)$", job)
    if condition and FORK_GUARD in condition.group(1):
        return True
    if condition and DISPATCH_ONLY in condition.group(1) and "||" not in condition.group(1):
        return True
    needs = re.search(r"(?m)^    needs: \[?([a-z0-9-, ]+)\]?$", job)
    for need in [need.strip() for need in needs.group(1).split(",")] if needs else []:
        expression = condition.group(1) if condition else ""
        requires_success = f"needs.{need}.result == 'success'" in expression or not re.search(
            r"\b(?:always|cancelled|failure|success)\(\)", expression
        )
        if requires_success and _skips_fork_prs(jobs, need):
            return True
    return False


def test_integration_jobs_that_run_on_fork_pull_requests_need_no_credentials():
    # The integration suite must keep the fork guards: the workflow may not gain
    # a job that runs fork PR code with credentials.
    jobs = _integration_jobs()
    skipped = {name for name in jobs if _skips_fork_prs(jobs, name)}
    assert skipped <= SKIPPED_ON_FORK_PRS
    for name in set(jobs) - skipped:
        assert (
            "secrets." not in jobs[name]
            and "secrets: inherit" not in jobs[name]
            and "id-token: write" not in jobs[name]
        ), f"{name} runs on fork PRs, which get no secrets or OIDC token"
    assert skipped == SKIPPED_ON_FORK_PRS


MEMBER_ONLY = 'contains(fromJSON(\'["MEMBER", "OWNER"]\'), github.event.comment.author_association)'


def _workflow(name):
    return (Path(__file__).parent.parent / ".github/workflows" / name).read_text()


def test_fork_integration_runs_only_authorized_pr_heads():
    workflow = _workflow("fork-integration.yml")
    authorize = workflow.split("\n  authorize:\n", 1)[1].split("\n  reject:\n", 1)[0]
    reject = workflow.split("\n  reject:\n", 1)[1].split("\n  integration:\n", 1)[0]
    integration = workflow.split("\n  integration:\n", 1)[1].split("\n  report:\n", 1)[0]
    gate = workflow.split("\n  security-gate:\n", 1)[1].split("\n  integration:\n", 1)[0]
    report = workflow.split("\n  report:\n", 1)[1]

    assert re.search(r"(?m)^on:\n  issue_comment:\n    types: \[created\]\n", workflow)
    assert "pull_request_target" not in workflow
    assert "actions/checkout" not in workflow, "Only integration.yml checks out the pinned commit"
    command = "startsWith(github.event.comment.body, '/integration-test ')"
    assert command in authorize and command in reject
    assert MEMBER_ONLY in authorize
    assert f"!{MEMBER_ONLY}" in reject
    # Integration runs PR code with CI secrets, so a contributor can't start it on their own PR.
    assert "CONTRIBUTOR" not in workflow
    assert "only Databricks org members can run integration tests" in reject
    assert "set -euo pipefail" in authorize
    assert "COMMENT_CREATED_AT: ${{ github.event.comment.created_at }}" in authorize
    assert '[[ "$sha" =~ ^[0-9a-f]{40}$ ]]' in authorize
    assert "state=pending" in authorize
    assert "needs: authorize" in gate
    assert "uses: ./.github/workflows/security-gate.yml" in gate
    assert "pr-number: ${{ github.event.issue.number }}" in gate
    assert "head-sha: ${{ needs.authorize.outputs.sha }}" in gate
    assert "actions: read" in gate and "secrets:" not in gate
    assert "needs: [authorize, security-gate]" in integration
    assert "if:" not in integration, "Both prerequisites must succeed before secrets are supplied"
    assert "group: fork-integration-${{ github.event.issue.number }}" in integration
    assert "uses: ./.github/workflows/integration.yml" in integration
    assert "ref: ${{ needs.authorize.outputs.sha }}" in integration
    # The one integration call runs every lane, so its own result (cancelled or
    # skipped included) is the whole reported status.
    assert "needs.authorize.result == 'success'" in report
    assert "needs: [authorize, security-gate, integration]" in report
    assert "RESULT: ${{ needs.integration.result }}" in report
    assert "SCAN_RESULT: ${{ needs.security-gate.result }}" in report
    assert "repos/$GITHUB_REPOSITORY/statuses/$SHA" in report
    assert "concurrency:" not in workflow.split("\njobs:\n", 1)[0], (
        "Workflow-level concurrency would let any PR comment cancel a run"
    )


HEAD = "0123456789abcdef0123456789abcdef01234567"
# Verified against the live API on the protected runner; a text change here must be re-verified.
PR_HEAD_JQ = '[.head.sha, (.head.repo.full_name // "")] | @tsv'


@pytest.mark.skipif(sys.platform == "win32", reason="the authorize step runs bash on Linux")
@pytest.mark.parametrize(
    ("comment", "head_repo", "pushed_at", "comment_created_at", "accepted", "reason"),
    [
        ("/integration-test", "fork/unity-gateway", "", "", False, "full 40-character"),
        (f"/integration-test {HEAD[:7]}", "fork/unity-gateway", "", "", False, "full 40-character"),
        (
            f"/integration-test {HEAD}",
            "fork/unity-gateway",
            "2026-12-05T12:00:00Z",
            "2026-12-05T12:00:01Z",
            True,
            "",
        ),
        (f"/integration-test {HEAD}", "databricks/unity-gateway", "", "", True, ""),
        (
            f"/integration-test {'1' * 40}",
            "fork/unity-gateway",
            "",
            "",
            False,
            "the PR head is now 0123456",
        ),
        ("/integration-test please", "fork/unity-gateway", "", "", False, "full 40-character"),
        (f"/integration-test {HEAD}", None, "", "", False, "fork repository no longer exists"),
        (
            f"/integration-test {HEAD}",
            "fork/unity-gateway",
            "2026-12-05T12:00:02Z",
            "2026-12-05T12:00:01Z",
            False,
            "pushed at or after",
        ),
        (
            f"/integration-test {HEAD}",
            "fork/unity-gateway",
            "2026-12-05T12:00:01Z",
            "2026-12-05T12:00:01Z",
            False,
            "pushed at or after",
        ),
        (
            f"/integration-test {HEAD}",
            "fork/unity-gateway",
            "",
            "2026-12-05T12:00:01Z",
            False,
            "could not verify",
        ),
        (
            f"/integration-test {HEAD}",
            "fork/unity-gateway",
            "2026-12-05T12:00:00Z",
            "",
            False,
            "could not verify",
        ),
        (
            f"/integration-test {HEAD}",
            "fork/unity-gateway",
            "not-a-timestamp",
            "2026-12-05T12:00:01Z",
            False,
            "could not verify",
        ),
        (
            f"/integration-test {HEAD}",
            "fork/unity-gateway",
            "api-error",
            "2026-12-05T12:00:01Z",
            False,
            "could not read",
        ),
    ],
)
def test_fork_integration_authorize_requires_the_full_reviewed_head(
    tmp_path, comment, head_repo, pushed_at, comment_created_at, accepted, reason
):
    workflow = _workflow("fork-integration.yml")
    authorize = workflow.split("\n  authorize:\n", 1)[1].split("\n  reject:\n", 1)[0]
    script = textwrap.dedent(authorize.split("        run: |\n", 1)[1])
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # What real gh prints for that query; any other --jq expression gets no output and is refused.
    (tmp_path / "pr.tsv").write_text(f"{HEAD}\t{head_repo or ''}\n")
    (tmp_path / "pushed-at").write_text(pushed_at)
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{tmp_path}/calls"\n'
        f"case \"$*\" in 'api repos/databricks/unity-gateway/pulls/7 --jq {PR_HEAD_JQ}')"
        f' cat "{tmp_path}/pr.tsv";;\n'
        "'api repos/fork/unity-gateway --jq .pushed_at // \"\"')\n"
        f' [ "$(cat "{tmp_path}/pushed-at")" != api-error ] || exit 1\n'
        f' cat "{tmp_path}/pushed-at";; esac\n'
    )
    fake_gh.chmod(0o755)
    output = tmp_path / "github-output"
    result = subprocess.run(
        ["bash", "-c", script],
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "databricks/unity-gateway",
            "GITHUB_OUTPUT": str(output),
            "PR_NUMBER": "7",
            "COMMENT_ID": "99",
            "COMMENT_BODY": comment,
            "COMMENT_CREATED_AT": comment_created_at,
            "RUN_URL": "https://example/run",
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    calls = (tmp_path / "calls").read_text()

    if accepted:
        assert result.returncode == 0, result.stdout + result.stderr
        assert output.read_text() == f"sha={HEAD}\n"
        assert f"statuses/{HEAD} -f state=pending" in calls
    else:
        assert result.returncode != 0
        assert not output.exists()
        assert reason in calls and "statuses/" not in calls


def test_fork_integration_github_api_jobs_run_on_allowlisted_runners():
    # The org IP allow list rejects GitHub API calls from GitHub-hosted runners.
    workflow = _workflow("fork-integration.yml")
    protected = "    runs-on:\n      group: databricks-protected-runner-group\n      labels: linux-ubuntu-latest\n"

    assert workflow.count(protected) == 3
    assert "runs-on: ubuntu-latest" not in workflow
    assert not re.search(r"(?m)^\s*[^#\n]*\bjq\s+-", workflow)


def test_no_workflow_uses_pull_request_target():
    # GitHub disables pull_request_target by default in public repos from 2026-11-02.
    workflows = sorted((Path(__file__).parent.parent / ".github/workflows").glob("*.yml"))

    assert workflows
    assert [path.name for path in workflows if "pull_request_target" in path.read_text()] == []


def _requires_gate_success(header):
    condition = re.search(r"(?m)^    if: (.*)$", header)
    if not condition:
        return False
    expression = condition[1].strip().removeprefix("${{").removesuffix("}}").strip()
    terms = []
    depth = 0
    quoted = False
    start = 0
    index = 0
    while index < len(expression):
        char = expression[index]
        if char == "'":
            quoted = not quoted
        elif not quoted:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth < 0:
                    return False
            elif depth == 0 and expression[index : index + 2] in ("&&", "||"):
                if expression[index : index + 2] == "||":
                    return False
                terms.append(expression[start:index].strip())
                index += 1
                start = index + 1
        index += 1
    terms.append(expression[start:].strip())
    return not quoted and depth == 0 and "needs.security-gate.result == 'success'" in terms


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        (
            "github.event_name != 'merge_group' && (github.event_name != 'pull_request' || !github.event.pull_request.draft) && needs.security-gate.result == 'success' && !cancelled()",
            True,
        ),
        ("needs.security-gate.result == 'success' || true", False),
        ("always() || needs.security-gate.result == 'success'", False),
        ("success() || needs.security-gate.result == 'success'", False),
        ("needs.security-gate.result == 'success' && success() || true", False),
        ("(needs.security-gate.result == 'success' || true) && success()", False),
        ("(needs.security-gate.result == 'success' && success()) || true", False),
    ],
)
def test_gate_success_condition_requires_a_top_level_guard(expression, expected):
    assert _requires_gate_success(f"    if: ${{{{ {expression} }}}}\n") is expected


def test_pr_jobs_with_credentials_require_a_successful_security_gate():
    workflows = Path(__file__).parent.parent / ".github/workflows"
    credential = re.compile(
        r"secrets\s*[.\[]|(?m:^\s*secrets:)|(?m:^\s*environment:)|"
        r"(?m:^\s*id-token:\s*write\b)|"
        r"\b(?:DATABRICKS_CLIENT_ID|DATABRICKS_CLIENT_SECRET|DATABRICKS_BEARER|"
        r"[A-Z0-9_]*SP_CLIENT_(?:ID|SECRET))\b"
    )
    # The secret-bearing integration workflow runs PR code only through these two callers.
    callers = {
        path.name
        for path in workflows.glob("*.yml")
        if "uses: ./.github/workflows/integration.yml" in path.read_text()
    }
    assert callers == {"ci.yml", "fork-integration.yml"}
    for workflow in callers:
        text = _workflow(workflow)
        header, body = text.split("\njobs:\n", 1)
        assert not credential.search(header), f"{workflow}: workflow-wide credentials"
        jobs = dict(
            re.findall(r"(?ms)^  ([A-Za-z0-9_-]+):\n(.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)", body)
        )
        for name, job in jobs.items():
            if name == "security-gate":
                assert not credential.search(job), (workflow, name)
                continue
            has_pr_token = workflow == "ci.yml" and "github.token" in job
            has_pr_write = workflow == "ci.yml" and re.search(
                r"(?m)^\s+[a-z][a-z-]*:\s*write\b", job
            )
            if (
                not credential.search(job)
                and not has_pr_token
                and not has_pr_write
                and "uses: ./.github/workflows/" not in job
            ):
                continue
            needs = re.search(r"(?m)^    needs: \[?([a-z0-9-, ]+)\]?$", job)
            assert needs and "security-gate" in needs[1].split(", "), (workflow, name)
            # GitHub's implicit success() is overridden by these status functions.
            job_header = job.split("\n    steps:", 1)[0]
            if (
                re.search(r"\b(?:always|failure|cancelled|success)\s*\(", job_header)
                or "needs.security-gate.result" in job_header
            ):
                assert _requires_gate_success(job_header), (workflow, name)

    ci = _workflow("ci.yml").split("\njobs:\n", 1)[1]
    jobs = dict(re.findall(r"(?ms)^  ([A-Za-z0-9_-]+):\n(.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)", ci))
    for name, job in jobs.items():
        if name == "security-gate":
            continue
        needs = re.search(r"(?m)^    needs: \[?([a-z0-9-, ]+)\]?$", job)
        assert needs and "security-gate" in needs[1].split(", "), name
    for name in ("unit-test-times", "e2e"):
        assert _requires_gate_success(jobs[name]), name
    for name in (
        "checks",
        "unit-linux",
        "unit-windows",
        "windows-provisioning",
        "vscode-extension",
    ):
        job = re.sub(
            r"(?m)^[ \t]*(?:DATABRICKS_CLIENT_ID|DATABRICKS_CLIENT_SECRET|DATABRICKS_BEARER|"
            r"[A-Z0-9_]*SP_CLIENT_(?:ID|SECRET)): ''$",
            "",
            jobs[name],
        )
        assert not credential.search(job), name


def test_credential_contract_rejects_replacing_an_empty_budget_secret(monkeypatch):
    workflow = _workflow

    def injected(name):
        text = workflow(name)
        if name == "ci.yml":
            text = text.replace(
                "DATABRICKS_BEARER: ''", "DATABRICKS_BEARER: ${{ secrets.TOKEN }}", 1
            )
        return text

    monkeypatch.setitem(
        test_pr_jobs_with_credentials_require_a_successful_security_gate.__globals__,
        "_workflow",
        injected,
    )
    with pytest.raises(AssertionError, match="checks"):
        test_pr_jobs_with_credentials_require_a_successful_security_gate()


@pytest.mark.parametrize(
    "prerequisites",
    [
        "",
        "    needs: security-gate\n    if: ${{ success() || true }}\n",
        "    needs: security-gate\n    if: ${{ needs.security-gate.result == 'success' || true }}\n",
        "    needs: security-gate\n    if: ${{ always() || needs.security-gate.result == 'success' }}\n",
        "    needs: security-gate\n    if: ${{ needs.security-gate.result == 'success' && success() || true }}\n",
        "    needs: security-gate\n    if: ${{ (needs.security-gate.result == 'success' || true) && success() }}\n",
    ],
)
def test_credential_contract_rejects_a_new_ungated_job(monkeypatch, prerequisites):
    workflow = _workflow
    ci = workflow("ci.yml") + (
        "\n  accidental-secret:\n    runs-on: ubuntu-latest\n"
        + prerequisites
        + "    env:\n      TOKEN: ${{ secrets.CI_TOKEN }}\n"
    )
    monkeypatch.setitem(
        globals(), "_workflow", lambda name: ci if name == "ci.yml" else workflow(name)
    )
    with pytest.raises(AssertionError, match="accidental-secret"):
        test_pr_jobs_with_credentials_require_a_successful_security_gate()


@pytest.mark.parametrize(
    ("job_name", "credential"),
    [
        ("deploy_prod", "    env:\n      TOKEN: ${{ secrets.CI_TOKEN }}\n"),
        ("Deploy", "    permissions:\n      id-token: write\n"),
        ("oidc-bypass", "    permissions:\n      id-token: write\n"),
        ("github-token-bypass", "    env:\n      GH_TOKEN: ${{ github.token }}\n"),
        ("write-permission-bypass", "    permissions:\n      contents: write\n"),
    ],
)
def test_credential_contract_rejects_write_or_token_bypasses(monkeypatch, job_name, credential):
    workflow = _workflow
    ci = workflow("ci.yml") + (
        f"\n  {job_name}:\n    runs-on: ubuntu-latest\n"
        "    needs: security-gate\n    if: ${{ always() }}\n" + credential
    )
    monkeypatch.setitem(
        globals(), "_workflow", lambda name: ci if name == "ci.yml" else workflow(name)
    )
    with pytest.raises(AssertionError, match=job_name):
        test_pr_jobs_with_credentials_require_a_successful_security_gate()


def test_gate_contract_rejects_an_audit_condition_that_bypasses_the_gate(monkeypatch):
    workflow = _workflow
    ci = workflow("ci.yml").replace(
        "if: ${{ !cancelled() && needs.security-gate.result == 'success' }}",
        "if: ${{ !cancelled() && needs.security-gate.result == 'success' || true }}",
        1,
    )
    monkeypatch.setitem(
        globals(), "_workflow", lambda name: ci if name == "ci.yml" else workflow(name)
    )
    with pytest.raises(AssertionError, match="unit-test-times"):
        test_pr_jobs_with_credentials_require_a_successful_security_gate()


def test_credential_contract_rejects_secrets_in_the_gate(monkeypatch):
    workflow = _workflow
    ci = workflow("ci.yml").replace(
        "    uses: ./.github/workflows/security-gate.yml\n",
        "    uses: ./.github/workflows/security-gate.yml\n    secrets: inherit\n",
        1,
    )
    monkeypatch.setitem(
        globals(), "_workflow", lambda name: ci if name == "ci.yml" else workflow(name)
    )
    with pytest.raises(AssertionError, match="security-gate"):
        test_pr_jobs_with_credentials_require_a_successful_security_gate()


def test_publisher_contract_rejects_a_new_ungated_job(monkeypatch):
    workflow = _workflow
    publish = (
        workflow("publish-skills-test.yml") + "\n  accidental-job:\n    runs-on: ubuntu-latest\n"
    )
    monkeypatch.setitem(
        globals(),
        "_workflow",
        lambda name: publish if name == "publish-skills-test.yml" else workflow(name),
    )
    with pytest.raises(AssertionError, match="accidental-job"):
        test_security_scan_provenance_and_gate()


def test_security_scan_provenance_and_gate():
    gate_job = (
        "  security-gate:\n    name: Security Gate\n    permissions:\n"
        "      actions: read\n    uses: ./.github/workflows/security-gate.yml\n"
    )
    ci = _workflow("ci.yml")
    publish = _workflow("publish-skills-test.yml")
    scan = _workflow("security-scan.yml")
    gate = _workflow("security-gate.yml")
    scan_jobs = _jobs("security-scan.yml")
    approval_jobs = _jobs("remove-ready-to-approve-on-push.yml")
    assert gate_job in ci and gate_job in publish
    jobs = dict(
        re.findall(
            r"(?ms)^  ([a-z0-9-]+):\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)",
            publish.split("\njobs:\n", 1)[1],
        )
    )
    gated = {"security-gate"}
    while True:
        previous = gated.copy()
        for name, job in jobs.items():
            needs = re.search(r"(?m)^    needs: \[?([a-z0-9-, ]+)\]?$", job)
            header = job.split("\n    steps:", 1)[0]
            overrides_success = re.search(r"\b(?:always|failure|cancelled|success)\s*\(", header)
            if (
                overrides_success or "needs.security-gate.result" in header
            ) and not _requires_gate_success(header):
                continue
            if needs and {need.strip() for need in needs[1].split(",")} <= gated:
                gated.add(name)
        if gated == previous:
            break
    assert set(jobs) == gated, f"Publisher jobs without a successful gate: {set(jobs) - gated}"
    assert "workflow_run:\n    workflows: [CI]\n    types: [requested]" in scan
    assert "group: databricks-ghec-public-repos-runner-group-small" in scan_jobs["resolve"]
    assert "labels: linux-ubuntu-latest-public-2core-8gb" in scan_jobs["resolve"]
    assert re.search(r"(?m)^    runs-on: ubuntu-latest$", scan_jobs["scan"])
    assert "group: databricks-ghec-public-repos-runner-group-small" in approval_jobs["invalidate"]
    assert "labels: linux-ubuntu-latest-public-2core-8gb" in approval_jobs["invalidate"]
    assert "workflow_call:" not in scan
    assert "group: security-scan-${{ github.event.workflow_run.id }}" in scan
    assert "cancel-in-progress: true" in scan
    assert "run-name: 'Security Scan for CI run ${{ github.event.workflow_run.id }}'" in scan
    assert "run-name: 'CI #${{ github.event.pull_request.number || github.run_id }}'" in ci
    assert 'origin "$POLICY_SHA"' in scan and "${{ github.workflow_sha }}" in scan
    assert "bootstrap" not in scan
    assert re.search(r"(?m)^on:\n  workflow_call:\n    inputs:\n", gate)
    assert "github.event_name == 'pull_request' || github.event_name == 'issue_comment'" in gate
    assert "PR_NUMBER: ${{ inputs.pr-number || github.event.pull_request.number }}" in gate
    assert "HEAD_SHA: ${{ inputs.head-sha || github.event.pull_request.head.sha }}" in gate
    assert "PR_UPDATED_AT: ${{ github.event.pull_request.updated_at }}" in gate
    assert "actions: read" in gate and "uses:" not in gate
    assert "${{ secrets." not in scan + gate
    # The PR's .gitattributes must not hide changes from the diff-based scans.
    assert 'git -C pr diff --no-renames --text --no-textconv "$BASE_SHA...HEAD" > pr.diff' in scan
    # Unquoted path lists, and no `# nosemgrep` waivers from the PR itself.
    assert 'git -C pr diff --no-renames --name-only -z "$BASE_SHA...HEAD" > changed.txt' in scan
    assert scan.count("--disable-nosem --metrics=off") == 2


@pytest.mark.parametrize(
    ("responses", "accepted", "polls"),
    [
        ([[{}]], True, 1),
        ([[{"status": "in_progress", "conclusion": None}], [{}]], True, 2),
        ([[], [{}]], True, 2),
        ([[]], False, 27),
        ([[{"status": "queued", "conclusion": None}]], False, 27),
        ([[{"created_at": "2026-11-12T00:00:00Z"}]], False, 27),
        ([[{"display_title": "Security Scan #8"}]], False, 27),
        ([[{"event": "pull_request"}]], False, 27),
        ([[{"event": "workflow_dispatch"}]], False, 27),
        ([[{"path": ".github/workflows/other.yml"}]], False, 27),
        ([[{"id": 2, "conclusion": "failure"}, {}]], False, 1),
        ([[{"conclusion": "failure"}, {"id": 2}]], True, 1),
    ]
    + [
        ([[{"conclusion": conclusion}]], False, 1)
        for conclusion in [
            "failure",
            "cancelled",
            "timed_out",
            "skipped",
            "neutral",
            "action_required",
        ]
    ],
)
def test_security_gate_waits_for_the_current_scan(monkeypatch, responses, accepted, polls):
    code, calls = _run_security_gate(monkeypatch, responses)
    assert (code == 0) == accepted
    assert calls == polls


@pytest.mark.parametrize(
    ("context", "trusted"),
    [
        *[
            ({"AUTHOR_ASSOCIATION": association}, True)
            for association in ("OWNER", "MEMBER", "COLLABORATOR")
        ],
        *[
            ({"AUTHOR_ASSOCIATION": association}, False)
            for association in ("CONTRIBUTOR", "NONE", "FIRST_TIME_CONTRIBUTOR", "")
        ],
        (
            {
                "PR_AUTHOR": "dependabot[bot]",
                "PR_AUTHOR_TYPE": "Bot",
                "PR_HEAD_REPO": "databricks/unity-gateway",
            },
            True,
        ),
        ({"PR_AUTHOR": "dependabot[bot]", "PR_AUTHOR_TYPE": "Bot"}, False),
        ({"PR_AUTHOR": "dependabot[bot]", "PR_HEAD_REPO": "databricks/unity-gateway"}, False),
        ({"PR_LABELS": json.dumps([f"skip-scan:{HEAD}"])}, False),
        ({"EVENT_NAME": "issue_comment", "AUTHOR_ASSOCIATION": "MEMBER"}, False),
    ],
)
def test_security_gate_skips_only_trusted_pr_authors(monkeypatch, capsys, context, trusted):
    observed = {}
    code, calls = _run_security_gate(monkeypatch, [[]], context=context, observed=observed)
    assert (code == 0) == trusted
    assert calls == (0 if trusted else 27)
    if trusted:
        assert not observed["fetches"] and not observed["sleeps"]
        assert "trusted author (author_association=" in capsys.readouterr().out


def _run_security_gate(
    monkeypatch,
    responses,
    *,
    authenticated=True,
    context=None,
    updated="2026-11-13T00:00:00Z",
    pr="7",
    sha=HEAD,
    request_change=None,
    api_error=None,
    api_errors=None,
    observed=None,
    first_scan_page_matches=False,
):
    body = _workflow("security-gate.yml").split("        run: |\n", 1)[1].split("\n      - ", 1)[0]
    script = textwrap.dedent(body).removeprefix("python3 - <<'PY'\n").removesuffix("PY")
    for key, value in {
        "EVENT_NAME": "pull_request",
        "AUTHOR_ASSOCIATION": "CONTRIBUTOR",
        "PR_AUTHOR": "contributor",
        "PR_AUTHOR_TYPE": "User",
        "PR_HEAD_REPO": "external/fork",
        "REPO": "databricks/unity-gateway",
        "PR_NUMBER": pr,
        "HEAD_SHA": sha,
        "PR_UPDATED_AT": updated,
        "GH_TOKEN": "test-token" if authenticated else "",
        "GITHUB_API_URL": "https://api.github.com",
        **(context or {}),
    }.items():
        monkeypatch.setenv(key, value)
    scan = {
        "id": 1,
        "path": ".github/workflows/security-scan.yml",
        "display_title": "Security Scan for CI run 42",
        "event": "workflow_run",
        "head_sha": "b" * 40,  # The trusted workflow runs at main, not the PR head.
        "created_at": "2026-11-13T00:00:00Z",
        "status": "completed",
        "conclusion": "success",
        "html_url": "https://example/scan/1",
        "pull_requests": [],  # GitHub can omit PR associations on fork runs.
    }
    request = {
        "id": 42,
        "path": ".github/workflows/ci.yml",
        "display_title": "CI #7",
        "event": "pull_request",
        "head_sha": HEAD,
        "created_at": "2026-11-13T00:00:00Z",
    } | (request_change or {})
    calls = {"request": 0, "scan": 0}
    fetches = []

    def pages(which, index):
        changes = responses() if callable(responses) else responses[min(index, len(responses) - 1)]
        runs = [request] if which == "request" else [scan | change for change in changes]
        first_page = (
            scan if which == "scan" and first_scan_page_matches else scan | {"path": "other.yml"}
        )
        return [
            {"workflow_runs": [first_page] * 100},
            {"workflow_runs": runs},
        ]

    def endpoint_kind(endpoint):
        if endpoint == (
            f"repos/databricks/unity-gateway/actions/runs?event=pull_request&head_sha={sha}&per_page=100"
        ):
            return "request"
        assert endpoint == (
            "repos/databricks/unity-gateway/actions/workflows/security-scan.yml/runs"
            "?event=workflow_run&created=%3E%3D2026-11-13T00:00:00Z&per_page=100"
        )
        return "scan"

    def fetch(request, timeout):
        assert request.get_header("Authorization") == (
            "Bearer test-token" if authenticated else None
        )
        assert timeout == 30
        fetches.append(request.full_url)
        if api_error:
            raise api_error
        if api_errors and len(fetches) in api_errors:
            raise api_errors[len(fetches)]
        endpoint, page = request.full_url.rsplit("&page=", 1)
        assert endpoint.startswith("https://api.github.com/")
        which = endpoint_kind(endpoint.removeprefix("https://api.github.com/"))
        if page == "1":
            calls[which] += 1
        return io.StringIO(json.dumps(pages(which, calls[which] - 1)[int(page) - 1]))

    slept = []
    monkeypatch.setattr(urllib.request, "urlopen", fetch)
    monkeypatch.setattr("time.sleep", slept.append)
    monkeypatch.setattr("time.time", lambda: 1794602000 + sum(slept))
    with pytest.raises(SystemExit) as result:
        exec(compile(script, "security-gate.yml", "exec"), {})
    if not api_errors and not api_error:
        assert slept == ([10] * 12 + [30] * 6 + [60] + [120] * 7)[: len(slept)]
    assert sum(slept) <= 20 * 60
    if max(calls.values()) == 27:
        assert sum(slept) == 20 * 60
    assert len(fetches) <= 56
    if observed is not None:
        observed.update(sleeps=slept, fetches=fetches)
    return result.value.code, max(calls.values())


@pytest.mark.parametrize(
    "change",
    [
        {"event": "push"},
        {"display_title": "CI #8"},
        {"path": ".github/workflows/other.yml"},
        {"created_at": "2026-11-12T00:00:00Z"},
        {"id": 43},  # A scan of request 42 cannot satisfy a different request.
    ],
)
def test_security_gate_rejects_a_scan_for_another_request(monkeypatch, change):
    code, calls = _run_security_gate(monkeypatch, [[{}]], request_change=change)
    assert code != 0 and calls == 27


@pytest.mark.parametrize("matches_commit", [True, False])
def test_security_gate_comment_requires_existing_scan_of_authorized_commit(
    monkeypatch, matches_commit
):
    # Comments arrive after the scan: reuse it without a PR-event freshness cutoff.
    sha = HEAD if matches_commit else "a" * 40
    code, calls = _run_security_gate(
        monkeypatch, [[{}]], updated="", sha=sha, context={"EVENT_NAME": "issue_comment"}
    )
    assert (code == 0) == matches_commit
    assert calls == (1 if matches_commit else 27)


@pytest.mark.parametrize(("pr", "sha"), [("", HEAD), ("0", HEAD), ("7", ""), ("7", "main")])
def test_security_gate_rejects_missing_or_invalid_authorized_commit(monkeypatch, pr, sha):
    code, calls = _run_security_gate(monkeypatch, [[{}]], updated="", pr=pr, sha=sha)
    assert code != 0 and calls == 0


@pytest.mark.parametrize("authenticated", [True, False])
def test_security_gate_supports_anonymous_and_authenticated_requests(monkeypatch, authenticated):
    code, _ = _run_security_gate(monkeypatch, [[{}]], authenticated=authenticated)
    assert code == 0


def test_security_gate_logs_each_scan_observation(monkeypatch, capsys):
    code, _ = _run_security_gate(monkeypatch, [[{"status": "queued", "conclusion": None}], [{}]])
    assert code == 0
    output = capsys.readouterr().out
    assert "Scan poll: queued" in output and "Scan poll: completed" in output


def test_security_gate_waits_through_anonymous_server_error_without_quota_headers(monkeypatch):
    error = urllib.error.HTTPError("https://api.github.com", 503, "failure", {}, None)
    observed = {}
    code, _ = _run_security_gate(
        monkeypatch, [[{}]], authenticated=False, api_errors={1: error}, observed=observed
    )
    assert code == 0 and observed["sleeps"] == [10]


def test_security_gate_explains_anonymous_primary_rate_limit(monkeypatch):
    error = urllib.error.HTTPError(
        "https://api.github.com",
        403,
        "rate limited",
        {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1794605000"},
        None,
    )
    code, _ = _run_security_gate(monkeypatch, [[{}]], authenticated=False, api_error=error)
    assert "60 requests/hour per IP" in str(code)


@pytest.mark.parametrize(
    "error",
    [
        *[
            urllib.error.HTTPError("https://api.github.com", status, "failure", {}, None)
            for status in (403, 404)
        ],
        urllib.error.URLError("unreachable"),
        TimeoutError("timed out"),
    ],
)
def test_security_gate_api_errors_block_ci(monkeypatch, error):
    code, _ = _run_security_gate(monkeypatch, [[{}]], api_error=error)
    assert str(code).startswith("::error::")
    assert "tests remain blocked" in code and "re-run failed CI jobs" in code


@pytest.mark.parametrize(
    "failure",
    [ConnectionResetError("body-secret"), http.client.IncompleteRead(b"body-secret", 1)],
)
def test_security_gate_fails_closed_when_forbidden_body_read_fails(monkeypatch, capsys, failure):
    class BrokenBody(io.BytesIO):
        def read(self, size=-1):
            raise failure

    error = urllib.error.HTTPError(
        "https://api.github.com", 403, "forbidden", {"X-Private": "header-secret"}, BrokenBody()
    )
    observed = {}
    code, _ = _run_security_gate(monkeypatch, [[{}]], api_error=error, observed=observed)
    captured = capsys.readouterr()
    output = str(code) + captured.out + captured.err
    assert str(code).startswith("::error::")
    assert "tests remain blocked" in code
    assert not observed["sleeps"] and len(observed["fetches"]) == 1
    assert all(secret not in output for secret in ("test-token", "header-secret", "body-secret"))


@pytest.mark.parametrize("status", [500, 502, 503, 504])
@pytest.mark.parametrize("failure_call", [1, 3, 4])
def test_security_gate_waits_through_transient_server_error(monkeypatch, status, failure_call):
    error = urllib.error.HTTPError("https://api.github.com", status, "failure", {}, None)
    observed = {}
    code, _ = _run_security_gate(
        monkeypatch, [[{}]], api_errors={failure_call: error}, observed=observed
    )
    assert code == 0
    assert observed["sleeps"] == [10]


@pytest.mark.parametrize("status", [500, 503, 504])
def test_security_gate_persistent_server_errors_still_fail_closed(monkeypatch, status):
    error = urllib.error.HTTPError("https://api.github.com", status, "failure", {}, None)
    observed = {}
    code, _ = _run_security_gate(monkeypatch, [[{}]], api_error=error, observed=observed)
    assert str(code).startswith("::error::")
    assert "did not complete" in code
    assert f"HTTP {status}" in code
    assert sum(observed["sleeps"]) == 20 * 60
    assert len(observed["fetches"]) == 27


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("failure_call", [1, 3, 4])
@pytest.mark.parametrize(("reset", "wait"), [(1794602003, 10), (1794602050, 51)])
def test_security_gate_waits_through_rate_limits(monkeypatch, status, failure_call, reset, wait):
    error = urllib.error.HTTPError(
        "https://api.github.com",
        status,
        "rate limited",
        {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)},
        None,
    )
    observed = {}
    code, _ = _run_security_gate(
        monkeypatch,
        [[{}]],
        authenticated=False,
        api_errors={failure_call: error},
        observed=observed,
    )
    assert code == 0
    assert observed["sleeps"] == [wait]


@pytest.mark.parametrize("reset", [None, "1794605000"])
def test_security_gate_waits_through_a_secondary_limit_without_retry_headers(monkeypatch, reset):
    headers = {"X-RateLimit-Remaining": "42"}
    if reset:
        headers["X-RateLimit-Reset"] = reset
    error = urllib.error.HTTPError(
        "https://api.github.com",
        403,
        "forbidden",
        headers,
        io.BytesIO(b'{"message":"You have exceeded a secondary rate limit."}'),
    )
    observed = {}
    code, _ = _run_security_gate(
        monkeypatch, [[{}]], authenticated=False, api_errors={1: error}, observed=observed
    )
    assert code == 0
    assert observed["sleeps"] == [60]


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize(("retry_after", "wait"), [(3, 10), (45, 45)])
def test_security_gate_honors_retry_after_without_a_reset_header(
    monkeypatch, status, retry_after, wait
):
    error = urllib.error.HTTPError(
        "https://api.github.com", status, "rate limited", {"Retry-After": str(retry_after)}, None
    )
    observed = {}
    code, _ = _run_security_gate(monkeypatch, [[{}]], api_errors={1: error}, observed=observed)
    assert code == 0
    assert observed["sleeps"] == [wait]


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize(
    ("reset", "retry_after", "wait"),
    [(1794602003, 45, 45), (1794602050, 3, 10), (1794602050, 50, 50)],
)
def test_security_gate_waits_for_both_rate_limit_headers(
    monkeypatch, status, reset, retry_after, wait
):
    error = urllib.error.HTTPError(
        "https://api.github.com",
        status,
        "rate limited",
        {
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(reset),
            "Retry-After": str(retry_after),
        },
        None,
    )
    observed = {}
    code, _ = _run_security_gate(monkeypatch, [[{}]], api_errors={1: error}, observed=observed)
    assert code == 0
    assert observed["sleeps"] == [wait]


@pytest.mark.parametrize("status", [429, 403])
def test_security_gate_waits_at_least_one_minute_without_rate_limit_headers(monkeypatch, status):
    body = io.BytesIO(b'{"message":"You have exceeded a secondary rate limit."}')
    error = urllib.error.HTTPError("https://api.github.com", status, "rate limited", {}, body)
    observed = {}
    code, _ = _run_security_gate(monkeypatch, [[{}]], api_errors={1: error}, observed=observed)
    assert code == 0
    assert observed["sleeps"] == [60]


def test_security_gate_ignores_primary_reset_when_secondary_retry_after_is_present(monkeypatch):
    error = urllib.error.HTTPError(
        "https://api.github.com",
        403,
        "forbidden",
        {"X-RateLimit-Remaining": "42", "X-RateLimit-Reset": "1794605000", "Retry-After": "60"},
        io.BytesIO(b'{"message":"You have exceeded a secondary rate limit."}'),
    )
    observed = {}
    code, _ = _run_security_gate(monkeypatch, [[{}]], api_errors={1: error}, observed=observed)
    assert code == 0
    assert observed["sleeps"] == [60]


def test_security_gate_backs_off_repeated_secondary_limits_within_budget(monkeypatch):
    errors = {
        call: urllib.error.HTTPError("https://api.github.com", 429, "rate limited", {}, None)
        for call in range(1, 6)
    }
    observed = {}
    code, _ = _run_security_gate(monkeypatch, [[{}]], api_errors=errors, observed=observed)
    assert "did not complete within 20 minutes" in code
    assert observed["sleeps"] == [60, 120, 240, 480, 300]
    assert len(observed["fetches"]) == 5


def test_security_gate_reserves_its_final_poll_after_repeated_rate_limits(monkeypatch):
    errors = {
        call: urllib.error.HTTPError(
            "https://api.github.com",
            429,
            "rate limited",
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(1794602000 + call)},
            None,
        )
        for call in range(1, 27)
    }

    def responses():
        return [{}] if time.time() >= 1794602100 else [{"status": "in_progress"}]

    observed = {}
    code, _ = _run_security_gate(monkeypatch, responses, api_errors=errors, observed=observed)
    assert code == 0
    assert sum(observed["sleeps"]) == 20 * 60


def test_security_gate_does_not_trust_a_partial_rate_limited_scan_listing(monkeypatch):
    error = urllib.error.HTTPError(
        "https://api.github.com", 429, "rate limited", {"X-RateLimit-Reset": "1794602003"}, None
    )
    code, _ = _run_security_gate(
        monkeypatch,
        [[{"id": 2, "conclusion": "failure"}]],
        api_errors={4: error},
        first_scan_page_matches=True,
    )
    assert code == 1


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("reset", [1794602003, 1794604000])
def test_security_gate_rate_limit_persists_until_the_existing_deadline(monkeypatch, status, reset):
    error = urllib.error.HTTPError(
        "https://api.github.com",
        status,
        "rate limited",
        {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)},
        None,
    )
    observed = {}
    code, _ = _run_security_gate(monkeypatch, [[{}]], api_error=error, observed=observed)
    assert f"HTTP {status}" in code
    assert str(reset) in code
    if reset == 1794604000:
        assert "outlasts the 20-minute wait" in code
        assert not observed["sleeps"]
        assert len(observed["fetches"]) == 1
    else:
        assert "did not complete within 20 minutes" in code
        assert sum(observed["sleeps"]) == 20 * 60
        assert len(observed["fetches"]) == 27


@pytest.mark.parametrize("status", [403, 429])
def test_security_gate_fails_immediately_when_retry_after_exceeds_budget(monkeypatch, status):
    error = urllib.error.HTTPError(
        "https://api.github.com", status, "rate limited", {"Retry-After": "1201"}, None
    )
    observed = {}
    code, _ = _run_security_gate(monkeypatch, [[{}]], api_error=error, observed=observed)
    assert "outlasts the 20-minute wait" in code
    assert f"HTTP {status}" in code and "1794603201" in code
    assert not observed["sleeps"] and len(observed["fetches"]) == 1


def test_security_gate_supports_required_workflow_events():
    workflow = _workflow("security-gate.yml")
    trigger = workflow.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]
    assert "  workflow_call:\n" in trigger
    assert "  pull_request:\n  merge_group:\n" in trigger
    assert "secrets:" not in workflow and "cancel-in-progress:" not in workflow
    for variable, expression in {
        "EVENT_NAME": "github.event_name",
        "AUTHOR_ASSOCIATION": "github.event.pull_request.author_association",
        "PR_AUTHOR": "github.event.pull_request.user.login",
        "PR_AUTHOR_TYPE": "github.event.pull_request.user.type",
        "PR_HEAD_REPO": "github.event.pull_request.head.repo.full_name",
    }.items():
        assert f"          {variable}: ${{{{ {expression} }}}}" in workflow


@pytest.mark.parametrize(
    ("event_name", "head_repo", "hosted", "waits"),
    [
        ("pull_request", "external/fork", True, True),
        ("pull_request", "databricks/unity-gateway", True, True),
        ("issue_comment", "", False, True),
        ("merge_group", "", True, False),
        ("push", "", True, False),
        ("schedule", "", True, False),
    ],
)
def test_security_gate_runner_and_token_respect_event_trust(event_name, head_repo, hosted, waits):
    workflow = _workflow("security-gate.yml")
    runner = re.search(r"runs-on: >-\n(.*?)\n    timeout-minutes:", workflow, re.S)[1]
    token = re.search(r"GH_TOKEN: (.*)", workflow)[1]
    wait_step = workflow.split("      - name: Wait for the shared Security Scan\n", 1)[1]
    condition = re.search(r"        if: (.*)", wait_step)[1]
    github = SimpleNamespace(
        event_name=event_name,
        repository="databricks/unity-gateway",
        token="test-token",
        event=SimpleNamespace(
            pull_request=SimpleNamespace(
                head=SimpleNamespace(repo=SimpleNamespace(full_name=head_repo))
            )
        ),
    )

    def evaluate(expression):
        expression = expression.strip().removeprefix("${{").removesuffix("}}")
        expression = " ".join(expression.replace("&&", " and ").replace("||", " or ").split())
        return eval(expression, {"__builtins__": {}}, {"github": github, "fromJSON": json.loads})

    assert evaluate(runner) == (
        "ubuntu-latest"
        if hosted
        else {
            "group": "databricks-ghec-public-repos-runner-group-small",
            "labels": "linux-ubuntu-latest-public-2core-8gb",
        }
    )
    assert evaluate(token) == ("" if hosted else "test-token")
    assert evaluate(condition) == waits


@pytest.mark.skipif(sys.platform == "win32", reason="the report step runs bash on Linux")
@pytest.mark.parametrize(
    ("scan_result", "integration_result", "state", "message"),
    [
        ("success", "success", "success", "Fork integration success"),
        ("success", "failure", "failure", "Fork integration failure"),
        ("failure", "skipped", "failure", "blocked by Security Scan (failure)"),
        ("cancelled", "skipped", "failure", "blocked by Security Scan (cancelled)"),
        ("skipped", "skipped", "failure", "blocked by Security Scan (skipped)"),
    ],
)
def test_fork_integration_reports_scan_failure_on_authorized_commit(
    tmp_path, scan_result, integration_result, state, message
):
    report = _workflow("fork-integration.yml").split("\n  report:\n", 1)[1]
    script = textwrap.dedent(report.split("        run: |\n", 1)[1])
    fake_gh = tmp_path / "gh"
    fake_gh.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n')
    fake_gh.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", script],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "CALLS": str(tmp_path / "calls"),
            "GITHUB_REPOSITORY": "databricks/unity-gateway",
            "PR_NUMBER": "7",
            "SHA": HEAD,
            "RESULT": integration_result,
            "SCAN_RESULT": scan_result,
            "RUN_URL": "https://example/run",
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text()
    assert f"statuses/{HEAD} -f state={state}" in calls
    assert message in calls


def test_user_journey_gate_runs_for_in_repo_prs_or_a_member_command():
    workflow = _workflow("user-journey-test-required.yml")
    trigger = workflow.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]

    assert "  pull_request:\n" in trigger and "  issue_comment:\n    types: [created]" in trigger
    assert "github.event.pull_request.head.repo.full_name == github.repository" in workflow
    assert "github.event.comment.body == '/user-journey-check'" in workflow
    assert MEMBER_ONLY in workflow
    assert "ref: ${{ github.event.repository.default_branch }}" in workflow
    assert "concurrency:" not in workflow.split("\njobs:\n", 1)[0]


def test_user_journey_fork_report_uses_the_evaluated_commit():
    report = _workflow("user-journey-test-required.yml").split(
        "Report the result on the fork PR", 1
    )[1]

    assert "SHA: ${{ steps.gate.outputs.sha }}" in report
    assert "repos/$GITHUB_REPOSITORY/statuses/$sha" in report
    assert "/pulls/" not in report and ".head.sha" not in report


def test_ug_review_accepts_member_comments_and_in_repo_labels_with_trusted_checkout():
    workflow = _workflow("ug-review.yml")

    assert re.search(r"(?m)^  issue_comment:\n    types: \[created\]\n", workflow)
    assert re.search(
        r"(?m)^on:\n  pull_request:\n    types: \[labeled, ready_for_review\]\n", workflow
    )
    assert (
        'contains(fromJSON(\'["ug-review", "code-review"]\'), github.event.label.name)' in workflow
    )
    assert "github.event.pull_request.head.repo.full_name == github.repository" in workflow
    assert "pull_request_target" not in workflow
    assert "github.event.comment.body == '/ug-review'" in workflow
    assert MEMBER_ONLY in workflow
    assert "ref: ${{ github.event.repository.default_branch }}" in workflow
    assert (
        "PR_NUMBER: ${{ github.event.pull_request.number || github.event.issue.number }}"
        in workflow
    )
    assert "concurrency:" not in workflow.split("\njobs:\n", 1)[0]


def test_integration_checkouts_and_caches_are_safe_for_fork_heads():
    # The workflow and the shared live-steps action must pin the ref, keep
    # checkout credentials out of PR hands, and skip the cache for pinned refs.
    checkouts = []
    caches = []
    for source, step_indent, field_indent in (
        (WORKFLOW.read_text(), "      ", "        "),
        (LIVE_STEPS.read_text(), "    ", "      "),
    ):
        checkouts += re.findall(
            rf"(?m)^{step_indent}- uses: actions/checkout@.*\n((?:{field_indent}.*\n)*)", source
        )
        caches += re.findall(
            rf"(?m)^{step_indent}- uses: .*setup-test-tools\n((?:{field_indent}.*\n)*)",
            source,
        )

    assert checkouts and caches
    for block in checkouts:
        assert "ref: ${{ inputs.ref || github.sha }}" in block, block
        assert "persist-credentials: false" in block, block
    for block in caches:
        # `enable-cache: false` touches no cache at all, so it is fork-safe too;
        # any enabled uv cache must be gated to non-fork runs.
        if "uv: 'true'" not in block:
            continue
        assert (
            "uv-enable-cache: ${{ inputs.ref == '' }}" in block or "uv-enable-cache: false" in block
        ), block


def test_windows_integration_ci_uses_shared_claude_version():
    contents = WORKFLOW.read_text()

    assert "  CLAUDE_VERSION: ${{ inputs.claude_version || '2.1.323' }}" in contents
    assert contents.count('"--claude-version", $env:CLAUDE_VERSION,') == 2


@pytest.mark.parametrize(
    "failed_job",
    [
        "installation",
        "installation-windows",
        "headless-windows",
        "cowork",
        "workspace",
        "smoke",
        "full",
        "full-codex-windows",
        "codex-relay",
        "anthropic-mps-copilot",
        "antigravity",
        "opencode",
        "copilot",
        "vscode",
        "managed",
        "managed-opencode",
        "codex-desktop-macos",
        "codex-desktop-windows",
        "dedicated-cuj-plan",
        "dedicated-cuj",
        "live-shard-times",
    ],
)
@pytest.mark.parametrize("job_result", ["success", "failure", "cancelled", "skipped"])
def test_integration_ci_gate_requires_every_job(failed_job, job_result):
    workflow = Path(__file__).parent.parent / ".github/workflows/integration.yml"
    gate = workflow.read_text().split("\n  cujs:\n", 1)[1]
    script = re.search(r"          python3 - <<'PY'\n(.*?)          PY", gate, re.DOTALL)
    assert script is not None
    results = {
        job: {"result": "success"}
        for job in (
            "installation",
            "installation-windows",
            "headless-windows",
            "cowork",
            "workspace",
            "smoke",
            "full",
            "full-codex-windows",
            "codex-relay",
            "anthropic-mps-copilot",
            "antigravity",
            "opencode",
            "copilot",
            "vscode",
            "managed",
            "managed-opencode",
            "codex-desktop-macos",
            "codex-desktop-windows",
            "dedicated-cuj-plan",
            "dedicated-cuj",
            "live-shard-times",
        )
    }
    results[failed_job]["result"] = job_result
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script.group(1))],
        env={"RESULTS": json.dumps(results)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    if job_result == "success":
        assert result.returncode == 0, result.stderr
        assert "All integration jobs passed:" in result.stdout
    else:
        assert result.returncode != 0
        assert f"Integration jobs did not pass: {failed_job}" in result.stderr


def _pytest_monkeypatch_nodes(source):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.arg) and node.arg == "monkeypatch":
            yield node
        elif isinstance(node, ast.Name) and node.id in {"monkeypatch", "MonkeyPatch"}:
            yield node
        elif isinstance(node, ast.Attribute) and node.attr == "MonkeyPatch":
            yield node
        elif isinstance(node, ast.alias) and (
            node.name in {"monkeypatch", "MonkeyPatch"}
            or node.asname in {"monkeypatch", "MonkeyPatch"}
        ):
            yield node
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            args = [*node.args, *(keyword.value for keyword in node.keywords)]
            if node.func.attr in {"getfixturevalue", "usefixtures"} and any(
                isinstance(arg, ast.Constant) and arg.value == "monkeypatch" for arg in args
            ):
                yield node


@pytest.mark.parametrize(
    "source, rejected",
    [
        ("def test_example(monkeypatch): pass", True),
        ("pytest.MonkeyPatch()", True),
        ("from pytest import MonkeyPatch as patch", True),
        ('request.getfixturevalue("monkeypatch")', True),
        ('request.getfixturevalue(argname="monkeypatch")', True),
        ('pytest.mark.usefixtures("monkeypatch")', True),
        ('"monkeypatch" in item.fixturenames', False),
    ],
)
def test_live_suite_monkeypatch_guard_recognizes_usage(source, rejected):
    assert bool(list(_pytest_monkeypatch_nodes(source))) is rejected


def test_live_suites_do_not_use_pytest_monkeypatch():
    root = Path(__file__).parent
    violations = []
    for suite in ("e2e_cuj", "integration", "cloud_integration"):
        paths = sorted((root / suite).rglob("*.py"))
        assert paths, suite
        for path in paths:
            violations.extend(
                f"{path.relative_to(root)}:{node.lineno}"
                for node in _pytest_monkeypatch_nodes(path.read_text(encoding="utf-8"))
            )
    assert not violations, "pytest monkeypatch is forbidden in live suites:\n" + "\n".join(
        violations
    )


def test_codex_desktop_journeys_expect_the_matcher_ug_writes():
    from tests.integration.utils.codex_desktop import UG_SPAWN_HOOK_MATCHER
    from ucode.smart_routing import codex_hooks

    assert UG_SPAWN_HOOK_MATCHER == codex_hooks.spawn_hook_group([])["matcher"]


def test_integration_suite_uses_only_public_process_boundaries():
    violations = []
    for path in (Path(__file__).parent / "integration").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            modules = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [node.module or ""]
            if any(module.split(".")[0] in {"ucode", "mock", "unittest"} for module in modules):
                violations.append(f"{path.name}:{node.lineno}: imports application or test doubles")
            if isinstance(node, ast.Name) and node.id in {
                "monkeypatch",
                "MonkeyPatch",
                "Mock",
                "MagicMock",
                "patch",
                "setattr",
                "delattr",
            }:
                violations.append(f"{path.name}:{node.lineno}: uses {node.id}")
            if isinstance(node, ast.Attribute) and node.attr in {
                "MonkeyPatch",
                "Mock",
                "MagicMock",
                "mock",
                "patch",
                "skip",
                "skipif",
                "xfail",
            }:
                violations.append(f"{path.name}:{node.lineno}: uses {node.attr}")
    assert not violations, "\n".join(violations)


def test_live_integration_cases_belong_to_exactly_one_ci_agent():
    for path in (Path(__file__).parent / "integration").glob("test_*.py"):
        tree = ast.parse(path.read_text())
        module_marks = _markers(
            node
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "pytestmark"
                for target in node.targets
            )
        )
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                marks = module_marks | _markers(node.decorator_list)
                if marks & {"live", "managed_fixture", "workspace_switch"}:
                    assert (
                        len(
                            marks
                            & {"claude", "codex", "opencode", "copilot", "antigravity", "vscode"}
                        )
                        == 1
                    ), node.name


def test_model_discovery_cases_match_current_launch_contract():
    root = Path(__file__).parent
    seen = []
    paths = [
        *root.glob("integration/test_ug_*_model_discovery.py"),
        *root.glob("e2e_cuj/test_cuj*_model_discovery.py"),
    ]
    for path in paths:
        source = path.read_text()
        assert "UG_ENABLE_MODEL_DISCOVERY" not in source, path.name
        tree = ast.parse(source)
        # Model locations are launch-only on main, never configure options.
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call):
                continue
            args = [arg.value for arg in call.args if isinstance(arg, ast.Constant)]
            if args and args[0] == "configure":
                assert "--model-location" not in args, path.name
        module_marks = _markers(
            node
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "pytestmark"
                for target in node.targets
            )
        )
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            match = re.match(r"test_case_(\d{2})_", node.name)
            if match is None:
                continue
            case = int(match.group(1))
            seen.append(case)
            marks = module_marks | _markers(node.decorator_list)
            expected = {"managed_fixture"} if case <= 6 else {"live"}
            assert marks & {"managed_fixture", "live"} == expected, node.name
            assert marks & {"claude", "codex"} == ({"claude"} if case % 2 else {"codex"}), node.name
            assert not any(arg.arg == "configured" for arg in node.args.args), node.name
            for value in ast.walk(node):
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    artifact = re.match(r"case-(\d{2})-", value.value)
                    if artifact:
                        assert int(artifact.group(1)) == case, (node.name, value.value)
    # Repository scenario numbers are consecutive, independent of the external
    # design document. Configured/fresh variants share their scenario number.
    expected_cases = set(range(1, 15))
    assert set(seen) == expected_cases
    assert len(seen) == 24
    for case in expected_cases:
        assert seen.count(case) == (1 if 7 <= case <= 10 else 2), case


@pytest.mark.parametrize("payload", [{}, {"coding_agent_configs": []}, []])
def test_unmanaged_discovery_accepts_an_empty_config_listing(payload):
    assert_no_managed_config(payload)


@pytest.mark.parametrize(
    "payload",
    [
        {"coding_agent_configs": [{"name": "coding-agent-configs/admin-policy"}]},
        [{"name": "coding-agent-configs/admin-policy"}],
    ],
)
def test_unmanaged_discovery_reports_published_config(payload):
    with pytest.raises(AssertionError, match="coding-agent-configs/admin-policy"):
        assert_no_managed_config(payload)


@pytest.mark.parametrize("payload", [None, "invalid", {"coding_agent_configs": {}}, [None]])
def test_unmanaged_discovery_rejects_malformed_config_listings(payload):
    with pytest.raises(AssertionError, match="Invalid CodingAgentConfig listing"):
        assert_no_managed_config(payload)


def test_smoke_covers_hosted_custom_oauth_and_headless_for_both_agents():
    smoke = set()
    for path in (Path(__file__).parent / "integration").glob("test_*.py"):
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, ast.FunctionDef) and "smoke" in _markers(node.decorator_list):
                smoke.add(node.name)
    assert smoke == {
        "test_ug_configure_claude_databricks",
        "test_ug_configure_codex_databricks",
        "test_ug_claude_custom_oauth_cli_boots",
        "test_ug_codex_custom_oauth_cli_boots",
        "test_ug_claude_headless_prompt_argument",
        "test_ug_codex_headless_prompt_argument",
    }


def test_integration_tests_describe_the_scenario_and_expected_result():
    root = Path(__file__).parent / "integration"
    violations = []
    for path in root.rglob("test_*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_"):
                continue
            description = ast.get_docstring(node) or ""
            if "Scenario:" not in description or "Expected:" not in description:
                violations.append(f"{path.name}:{node.lineno}: describe Scenario and Expected")
            if any(arg.arg == "configured" for arg in node.args.args):
                violations.append(f"{path.name}:{node.lineno}: setup must be visible in the test")
    assert not violations, "\n".join(violations)


def test_live_suites_use_fresh_id_for_random_ids():
    root = Path(__file__).parent
    helper = root / "integration/utils/evidence.py"
    offenders = [
        str(path.relative_to(root))
        for suite in ("integration", "e2e_cuj")
        for path in (root / suite).rglob("*.py")
        if path != helper and "uuid4(" in path.read_text(encoding="utf-8")
    ]
    assert not offenders, f"Use fresh_id() from integration/utils/evidence.py: {offenders}"


@pytest.mark.skipif(sys.platform == "win32", reason="CI parses these on Linux runners")
def test_cowork_shell_scripts_parse():
    # The ${VAR:?message} word re-parses quotes, so an apostrophe in it breaks the whole script;
    # bash -n keeps that from reaching a macOS lane.
    scripts = sorted((Path(__file__).parent.parent / "scripts/cowork-inference").rglob("*.sh"))
    assert scripts
    for path in scripts:
        result = subprocess.run(
            ["bash", "-n", str(path)], capture_output=True, text=True, timeout=10
        )
        assert result.returncode == 0, f"{path}: {result.stderr}"


@pytest.mark.parametrize(
    ("job_name", "matrix_input"),
    [("cowork-inference-windows", "windows_sources"), ("cowork-inference-macos", "macos_sources")],
)
def test_cowork_ci_permissions_and_required_gate(job_name, matrix_input):
    jobs = _cowork_jobs()
    job = jobs[job_name]
    assert "github.event_name != 'merge_group'" in job
    condition = re.search(r"(?m)^    if: (.*)$", job)
    assert condition is not None
    assert condition.group(1) == (
        f"${{{{ inputs.{matrix_input} != '[]' && github.event_name != 'merge_group' && "
        "(github.event_name != 'pull_request' || "
        "github.event.pull_request.head.repo.full_name == github.repository) }}"
    )
    assert "id-token:" not in job
    # The lane stays required: the job itself is never softened, and only the
    # quarantine flags may keep one quarantined assert step from failing it
    # (docs/flaky-test-quarantine.md).
    assert not re.search(r"(?m)^    continue-on-error:", job)
    softened = re.findall(r"(?m)^        continue-on-error: (.+)$", job)
    assert softened
    # Softening is caller-controlled: CI softens a quarantined check, the Scheduled
    # Flaky Test Runs workflow never softens a quarantined one (docs/flaky-test-quarantine.md);
    # it softens only the prerequisite journey when that journey's own check is not
    # quarantined. The plain `true` steps (staging probes) stay advisory for both; the
    # quarantine download is advisory only outside strict mode, where a missing list
    # would skip every check.
    prerequisite_flag = "inference" if job_name.endswith("windows") else "file"
    prerequisite = (
        f"${{{{ inputs.strict != true && steps.quarantine.outputs.{prerequisite_flag} == 'true' "
        f"|| inputs.strict == true && steps.quarantine.outputs.{prerequisite_flag} != 'true' }}}}"
    )
    assert softened.count(prerequisite) == 1
    strict_softened = [s for s in softened if "|| inputs.strict == true" in s]
    assert strict_softened == [prerequisite]
    assert all(
        s.startswith("${{ inputs.strict != true && steps.quarantine.outputs.")
        for s in softened
        if s not in ("true", "${{ inputs.strict != true }}")
    )
    needs = re.search(r"(?m)^    needs: \[([^\]]+)\]$", _integration_jobs()["cujs"])
    assert needs is not None
    # The aggregator waits for the one Cowork caller job, which waits on every lane.
    assert "cowork" in {name.strip() for name in needs.group(1).split(",")}
    for caller in ("ci.yml", "fork-integration.yml"):
        integration = _workflow(caller).split("\n  integration:\n", 1)[1].split("\n  #", 1)[0]
        integration = re.split(r"\n  [a-z-]+:\n", integration, maxsplit=1)[0]
        assert "id-token:" not in integration


@pytest.mark.parametrize("job_name", ["cowork-inference-windows", "cowork-inference-macos"])
def test_cowork_ci_uses_hosted_and_relay_sources_without_legacy_direct_mps(job_name):
    job = _cowork_jobs()[job_name]
    assert "      fail-fast: false\n" in job
    sources = (
        _cowork_input_default("windows_sources")
        if job_name.endswith("windows")
        else _cowork_input_default("macos_sources")
    )
    by_id = {entry["id"]: entry for entry in sources}
    assert (
        by_id["databricks"].items()
        >= {"provider": "", "model": "system.ai.claude-haiku-4-5", "relay": False}.items()
    )
    assert (
        by_id["anthropic-relay"].items()
        >= {
            "provider": "main.ucode.ci_e2e_anthropic_relay_mps",
            "model": "claude-haiku-4-5-20251001",
            "relay": True,
        }.items()
    )
    assert "main.ucode.ci_e2e_anthropic_nonrelay_mps" not in job
    for variable in ("PROVIDER", "MODEL", "RELAY"):
        assert f"      UG_COWORK_{variable}: ${{{{ matrix.source.{variable.lower()} }}}}\n" in job
    # Only the relay source receives the subscription token.
    tokens = re.findall(r"(?m)^\s+CLAUDE_CODE_OAUTH_TOKEN: (.*)$", job)
    assert tokens
    # The Windows job defines the shared budget clock inline, whose secret-free env
    # also blanks the token; on real steps only the relay expression appears.
    assert set(tokens) == {
        "${{ matrix.source.relay && secrets.CLAUDE_CODE_OAUTH_TOKEN || '' }}",
    } | ({"''"} if job_name.endswith("windows") else set())
    artifact = "cowork-inference" if job_name.endswith("windows") else "cowork-inference-macos"
    assert re.findall(r"(?m)^          name: (cowork-inference.*)$", job) == [
        f"{artifact}-${{{{ matrix.source.id }}}}"
    ]


@pytest.mark.parametrize("job_name", ["cowork-inference-windows", "cowork-inference-macos"])
def test_cowork_ci_runs_mcp_web_search_after_inference(job_name):
    job = _cowork_jobs()[job_name]
    configure = job.index("      - name: Configure ")
    assert job.index("databricks-cli-version: 1.17.0") < configure
    step = job.split("      - name: Assert Cowork MCP web search\n", 1)[1].split(
        "      - name: ", 1
    )[0]
    check_condition = (
        " && contains(matrix.source.checks, 'mcp')" if job_name.endswith("macos") else ""
    )
    strict_gate = " && (inputs.strict != true || steps.quarantine.outputs.mcp == 'true')"
    assert (
        "        if: ${{ !cancelled() && steps.cowork-inference.outcome == 'success'"
        + check_condition
        + strict_gate
        + " }}\n"
    ) in step
    # `ug mcp add` and the connector proxy authenticate against the e2e workspace.
    if job_name.endswith("macos"):
        inference = job.split("      - name: Configure and assert Cowork inference", 1)[1].split(
            "      - name: ", 1
        )[0]
        assert "UCODE_TEST_WORKSPACE: ${{ secrets.UCODE_TEST_WORKSPACE }}" in inference
        assert "DATABRICKS_BEARER: ${{ secrets.DATABRICKS_BEARER }}" in inference
        assert "--capability inference-file" in job
        # The inference step folds in the file check; MCP web search runs in its
        # own step with the lane's workspace credentials.
        assert "--capability mcp\n" in step
        assert "UCODE_TEST_WORKSPACE: ${{ secrets.UCODE_TEST_WORKSPACE }}" in step
        assert "DATABRICKS_BEARER: ${{ secrets.DATABRICKS_BEARER }}" in step
    else:
        assert "UCODE_TEST_WORKSPACE: ${{ secrets.UCODE_TEST_WORKSPACE }}" in step
        assert "DATABRICKS_BEARER: ${{ secrets.DATABRICKS_BEARER }}" in step
        assert "-Capability mcp" in step
    # The PAT minted for Desktop's connectors is revoked even when the job fails.
    revoke = job.split("      - name: Revoke the Desktop PAT\n", 1)[1].split("      - name: ", 1)[0]
    assert "        if: always()\n" in revoke
    assert "desktop-pat.py revoke" in revoke
    assert "DATABRICKS_BEARER: ${{ secrets.DATABRICKS_BEARER }}" in revoke
    # configure selects the MCP service for Desktop's connectors.
    assert "      UG_COWORK_MCP: true\n" in job


@pytest.mark.parametrize(
    ("job_name", "ids"),
    [
        (
            "cowork-inference-windows",
            [
                "inference=cowork::windows::${{ matrix.source.id }}::inference",
                "file=cowork::windows::${{ matrix.source.id }}::file",
                "skill=cowork::windows::${{ matrix.source.id }}::skill",
                "mcp=cowork::windows::${{ matrix.source.id }}::mcp",
                "routing=cowork::windows::${{ matrix.source.id }}::routing",
            ],
        ),
        (
            "cowork-inference-macos",
            [
                "file=cowork::macos::${{ matrix.source.id }}::file",
                "skill=cowork::macos::${{ matrix.source.id }}::skill",
                "mcp=cowork::macos::${{ matrix.source.id }}::mcp",
                "routing-on=cowork::macos::${{ matrix.source.id }}::routing-on",
                "routing-off=cowork::macos::${{ matrix.source.id }}::routing-off",
            ],
        ),
        (
            "cowork-inference-staging",
            ["quarantined=cowork::staging::anthropic::${{ matrix.check.id }}"],
        ),
    ],
)
def test_cowork_lanes_quarantine_only_their_assert_steps(job_name, ids):
    """The Cowork lanes are UI automation, not pytest, so the plugin cannot skip them:
    the check step maps their cowork:: ids onto flags that soften exactly the assert
    steps, never the setup, cleanup or evidence steps
    (docs/flaky-test-quarantine.md)."""
    job = _cowork_jobs()[job_name]
    for pair in ids:
        assert pair in job, pair
    # The first Cowork job defines the shared step; the others reference it.
    check = re.search(r"(?m)^      - [&*]cowork-quarantine-check$", job)
    assert check is not None, job_name
    download = re.search(r"(?m)^      - [&*]quarantine-download$", job)
    assert download is not None and download.start() < check.start(), job_name
    first_assert = re.search(r"(?m)^      - name: (?:Configure and assert|Assert) Cowork", job)
    assert first_assert is not None, job_name
    assert check.end() < first_assert.start(), job_name
    softened = re.findall(
        r"(?m)^        continue-on-error: \$\{\{ inputs\.strict != true && steps\.quarantine\.outputs\.",
        job,
    )
    assert len(softened) == len(
        re.findall(r"(?m)^      - name: (?:Configure and assert|Assert) Cowork", job)
    ), job_name
    for step in re.split(r"(?m)^      - ", job)[1:]:
        if re.search(r"(?m)^        continue-on-error: \$\{\{ steps\.quarantine\.outputs\.", step):
            assert re.match(r"name: (?:Configure and assert|Assert) Cowork", step.split("\n", 1)[0])


def test_staging_cowork_lane_runs_desktop_tasks_in_parallel_on_protected_runners():
    jobs = _cowork_jobs()
    job = jobs["cowork-inference-staging"]
    assert "UCODE_TEST_WORKSPACE: https://dbc-1bb9e8f5-bf3a.staging.cloud.databricks.com" in job
    assert "DATABRICKS_CLIENT_ID: 39206fba-a07b-4954-b8f9-4a1c9c069bba" in job
    assert "DATABRICKS_CLIENT_SECRET: ${{ secrets.UG_ANTHROPIC_MPS_CLIENT_SECRET }}" in job
    assert "DATABRICKS_BEARER:" not in job
    # Staging rejects GitHub-hosted runners, so the Desktop tasks stay on the protected group.
    assert "group: databricks-protected-runner-group" in job
    assert "labels: windows-server-latest" in job
    assert "      UG_COWORK_PROVIDER: main.ucode.dont_delete_ci_company_anthropic_mps\n" in job
    assert "      UG_COWORK_MODEL: claude-haiku-4-5-20251001\n" in job
    assert "      UG_COWORK_RELAY: false\n" in job
    assert "      UG_COWORK_MCP: true\n" in job
    # Build artifacts may precede the lane; CLI test shards must still run beside it.
    assert re.search(r"(?m)^    needs: \[cowork-build-wheels\]$", job)
    assert "github.event_name != 'merge_group'" in job
    assert f"({FORK_GUARD})" in job
    # The three legs run side by side: the provider service reports no configured rate
    # limits and already serves the lane's concurrent Claude shards (#1824).
    assert "fail-fast: false" in job
    assert "Cowork desktop tasks · Staging Anthropic MPS · ${{ matrix.check.name }}" in job
    assert "UG_COWORK_TASK: ${{ matrix.check.task }}" in job
    # The Databricks CLI is on PATH before the checks: Desktop's credential helper and
    # the connector proxy resolve the PAT profile through `databricks auth profiles`, and
    # this lane has no DATABRICKS_BEARER to short-circuit that resolution with. Configure's
    # own winget bootstrap only fixes the configure process, never the later steps.
    assert job.index("databricks-cli-version: 1.17.0") < job.index(
        "name: Assert Cowork inference through Windows UI Automation"
    )
    # Every leg completes gateway onboarding; the skill leg also runs inference so its
    # plugin commands can reuse the resulting Cowork account directory.
    inference = job.split(
        "      - name: Assert Cowork inference through Windows UI Automation\n", 1
    )[1].split("      - name: ", 1)[0]
    assert (
        "        if: ${{ !cancelled() && steps.desktop-configure.outcome == 'success' }}\n"
        in inference
    )
    task = job.split("      - name: Assert Cowork ${{ matrix.check.task_name }}\n", 1)[1].split(
        "      - name: ", 1
    )[0]
    assert (
        "        if: ${{ !cancelled() && steps.desktop-inference.outcome == 'success' }}\n" in task
    )
    assert '-Capability "$env:UG_COWORK_TASK"' in task
    assert task.count("test-task.ps1") == 1
    # Every Cowork check stays a matrix leg; dropping one must fail here.
    assert sorted(entry["task"] for entry in _cowork_input_default("staging_checks")) == [
        "file",
        "mcp",
        "skill",
    ]
    # The staging lane's PAT is minted through the rerunnable bearer command.
    assert "DATABRICKS_BEARER_COMMAND=" in job
    revoke = job.split("      - name: Revoke the Desktop PAT\n", 1)[1].split("      - name: ", 1)[0]
    assert (
        "        if: ${{ always() && steps.desktop-dependencies.outcome == 'success' }}\n" in revoke
    )
    assert "desktop-pat.py revoke" in revoke
    assert "name: cowork-inference-staging-${{ matrix.check.id }}\n" in job
    assert "${{ runner.temp }}/cowork-inference/mcp/\n" in job
    # The CLI lane no longer carries the Desktop steps; they are out of the shared live steps.
    workflow = (Path(__file__).parent.parent / ".github/workflows/integration.yml").read_text()
    assert "UG_COWORK_DESKTOP" not in workflow
    live_steps = LIVE_STEPS.read_text()
    assert "Install Claude Desktop" not in live_steps
    opted_in = [name for name, body in jobs.items() if "\n      UG_COWORK_MCP:" in body]
    assert sorted(opted_in) == [
        "cowork-inference-macos",
        "cowork-inference-staging",
        "cowork-inference-windows",
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="required-e2e runs on Linux")
@pytest.mark.parametrize(
    ("event", "integration_result", "passes"),
    [
        ("pull_request", "success", True),
        ("pull_request", "failure", False),
        ("pull_request", "cancelled", False),
        ("pull_request", "skipped", False),
        ("push", "failure", False),
        ("merge_group", "skipped", True),
    ],
)
@pytest.mark.parametrize("gate_result", ["success", "failure", "skipped", "cancelled"])
def test_required_e2e_enforces_integration_result(
    tmp_path, event, integration_result, passes, gate_result
):
    required = _workflow("ci.yml").split("\n  required-e2e:\n", 1)[1]
    script = textwrap.dedent(required.split("        run: |\n", 1)[1].split("\n      - ", 1)[0])
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        env={
            **os.environ,
            "EVENT_NAME": event,
            "GITHUB_EVENT_NAME": event,
            "GITHUB_ENV": str(tmp_path / "env"),
            "BUDGET_PYTHON": sys.executable,
            "GATE_RESULT": gate_result,
            "RESULT": "success",
            "INTEGRATION_RESULT": integration_result,
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert (result.returncode == 0) is (passes and gate_result == "success"), result.stderr


def test_vscode_lane_pins_vscode_and_copilot_and_blocks_the_gate():
    # The VS Code lane's runner setup and the version plumbing it shares with
    # every live lane live in the action.
    workflow = WORKFLOW.read_text()
    action = LIVE_STEPS.read_text()
    jobs = _integration_jobs()
    job = jobs["vscode"]
    assert "  VSCODE_VERSION: ${{ inputs.vscode_version || '1.148.0' }}" in workflow
    assert (
        'vscode) args=(--copilot-version "$COPILOT_VERSION" --vscode-version "$VSCODE_VERSION") ;;'
        in action
    )
    # The Windows leg's pass rate keeps it in the advisory workflow, not here.
    assert "runs-on: ubuntu-22.04" in job
    assert "matrix" not in job
    assert "AGENT: vscode" in job
    assert "TEST_MARKER: live and vscode" in job
    assert (
        "    - name: Install a virtual display for VS Code\n"
        "      if: ${{ env.AGENT == 'vscode' && runner.os == 'Linux' }}\n"
        "      shell: bash\n"
        "      run: sudo apt-get update && sudo apt-get install -y --no-install-recommends xvfb"
    ) in action
    assert "vscode" in _cujs_needs()
    windows = _advisory_jobs()["vscode-windows"]
    assert re.search(r"(?m)^    runs-on: windows-latest$", windows)
    assert "AGENT: vscode" in windows
    assert "TEST_MARKER: live and vscode" in windows
    assert "needs: workspace" in windows


def test_latest_harness_drives_the_newest_vscode_and_copilot():
    workflow = _workflow("harness-latest.yml")
    resolver, harness = workflow.split("\n  harness-latest:\n", 1)
    assert "npm view @github/copilot@latest version" in resolver
    assert "https://update.code.visualstudio.com/api/update/linux-x64/stable/latest" in resolver
    for output in ("copilot", "vscode", "vscode_sha256"):
        assert f"needs.resolve-versions.outputs.{output}" in harness
    assert "- suite: vscode\n            runner: ubuntu-22.04\n" in harness
    assert "marker: harness_latest and vscode" in harness
    assert (
        'args=(--copilot-version "$COPILOT_VERSION" --vscode-version "$VSCODE_VERSION"\n'
        '              --vscode-sha256 "$VSCODE_SHA256")'
    ) in harness
    assert "if: ${{ matrix.suite == 'vscode' }}" in harness


@pytest.mark.skipif(sys.platform == "win32", reason="required-tests runs on Linux")
@pytest.mark.parametrize(
    "failing",
    [
        None,
        "GATE_RESULT",
        "LINT_RESULT",
        "RESULT",
        "WINDOWS_RESULT",
        "PROVISIONING_RESULT",
        "VSCODE_EXTENSION_RESULT",
        "CURSOR_CLI_RESULT",
    ],
)
@pytest.mark.parametrize("bad", ["failure", "skipped", "cancelled"])
def test_required_tests_enforces_lint_result(tmp_path, failing, bad):
    required = (
        _workflow("ci.yml").split("\n  required-tests:\n", 1)[1].split("\n  required-e2e:\n")[0]
    )
    assert (
        "    needs: [security-gate, checks, unit-linux, unit-windows, unit-test-times, "
        "windows-provisioning, vscode-extension, cursor-cli-e2e]\n" in required
    )
    script = required.split("        run: |", 1)[1].split("\n      - ", 1)[0]
    names = [
        "GATE_RESULT",
        "LINT_RESULT",
        "RESULT",
        "WINDOWS_RESULT",
        "PROVISIONING_RESULT",
        "VSCODE_EXTENSION_RESULT",
        "CURSOR_CLI_RESULT",
    ]
    env = {
        **os.environ,
        **dict.fromkeys(names, "success"),
        "COVERAGE_RESULT": "success",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_ENV": str(tmp_path / "env"),
        "BUDGET_PYTHON": sys.executable,
    }
    if failing:
        env[failing] = bad
    result = subprocess.run(
        ["/bin/bash", "-c", textwrap.dedent(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert (result.returncode == 0) is (failing is None), result.stderr


def test_integration_requires_a_passing_security_gate():
    # `!cancelled()` alone would let integration receive secrets after a failed scan.
    integration = (
        _workflow("ci.yml").split("\n  integration:\n", 1)[1].split("\n  required-tests:\n")[0]
    )
    condition = re.search(r"(?m)^    if: (.*)$", integration).group(1)
    assert "needs.security-gate.result == 'success'" in condition
    assert "security-gate" in re.search(r"(?m)^    needs: (.*)$", integration).group(1)


@pytest.mark.parametrize(
    ("args", "workspace", "workers"),
    [
        # The unit CI job passes only --ignore=tests/test_e2e.py, which pytest keeps out of args.
        ([], "", None),
        (["tests/test_cli.py"], "", None),
        (["tests/test_e2e.py"], "", 0),
        (["tests/test_e2e.py::TestUnityGateway"], "", 0),
        ([], "https://workspace.example", 0),
    ],
)
def test_live_runs_stay_serial_under_xdist(monkeypatch, args, workspace, workers):
    from tests import conftest

    monkeypatch.setenv("UCODE_TEST_WORKSPACE", workspace)
    assert conftest.pytest_xdist_auto_num_workers(SimpleNamespace(args=args)) == workers


@pytest.mark.parametrize(
    ("args", "parallel"),
    [
        # Deselect every live test: the hook decides the worker count before collection.
        (["tests/test_e2e.py", "-k", "no_such_test"], False),
        (["tests/test_jsonc.py"], True),
    ],
)
def test_pytest_discovers_the_serial_live_hook(args, parallel):
    # The child run must not inherit this CI shard or overwrite its coverage report.
    skip = {"UCODE_TEST_WORKSPACE", "UG_TEST_SHARD", "UG_TEST_SHARD_REPORT", "PYTEST_ADDOPTS"}
    # Two workers: enough to show the hook left unit runs parallel without starting one child
    # worker per CPU inside every parent xdist worker.
    env = {key: value for key, value in os.environ.items() if key not in skip}
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = "2"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args],
        cwd=Path(__file__).parent.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode in (0, 5), result.stdout + result.stderr
    assert ("workers [" in result.stdout) is parallel, result.stdout


def test_unit_shards_run_every_test_exactly_once():
    from tests import shard

    files = [f"tests/test_{name}.py" for name in "abcdefgh"]
    slow = {"tests/test_a.py::test_0": 9.0, "tests/test_a.py::test_1": 3.0}
    times = {"files": {"tests/test_a.py": [40.0, 100], "tests/test_b.py": [0.5, 10]}, "slow": slow}
    nodeids = [
        f"{path}::test_{index}" for path in files for index in range(100 if "_a" in path else 10)
    ]
    # Files the timings lack weigh their estimate, which splits each into chunks.
    estimates = dict.fromkeys(files[2:], 12.0)
    for total, unrecorded in itertools.product((1, 3, 20, 40), (None, estimates)):
        plan = shard.plan(files, total, times, unrecorded)
        # Identical on every shard.
        assert plan == shard.plan(list(files), total, times, unrecorded and dict(unrecorded))
        owners = [
            [
                index
                for index, owned in enumerate(shard.owned_tests(units, nodeids, set(slow)))
                if owned
            ]
            for units in plan
        ]
        assert sorted(index for owned in owners for index in owned) == list(range(len(nodeids)))
    # Slow tests are units of their own; the rest of a slow file spreads across shards.
    plan = shard.plan(files, 8, times)
    assert sum(("test", "tests/test_a.py::test_0") in units for units in plan) == 1
    owners = {
        index for index, units in enumerate(plan) for unit in units if unit[1] == "tests/test_a.py"
    }
    # 40 s less 12 s of slow tests leaves 28 s: seven 4-second chunks on seven shards.
    assert len(owners) == 7
    assert shard.test_files() == sorted(
        f"tests/{path.name}"
        for path in Path(shard.TESTS).glob("test_*.py")
        if path.name != "test_e2e.py"
    )


def test_unit_shard_loads_stay_balanced():
    from tests import shard

    for system, total in (("Linux", 24), ("Windows", 64)):
        times = shard.load_times(system)
        assert all(seconds >= shard.SLOW_SECONDS for seconds in times["slow"].values())
        files = shard.test_files()
        unrecorded = shard.unrecorded_seconds(files, times)
        plan = shard.plan(files, total, times, unrecorded)
        units = sorted(unit for owned in plan for unit in owned)
        assert len(units) == len(set(units))
        weights = []
        for owned in plan:
            load = 0.0
            for unit in owned:
                if unit[0] == "test":
                    load += times["slow"][unit[1]]
                else:
                    slow = sum(v for k, v in times["slow"].items() if shard.file_of(k) == unit[1])
                    seconds = shard.file_seconds(unit[1], times, unrecorded)
                    load += max(seconds - slow, 0.0) / unit[3]
            weights.append(load)
        assert max(weights) - min(weights) <= max(times["slow"].values()), weights


def test_an_unrecorded_test_file_is_weighed_by_its_tests(tmp_path):
    """A large file missing from the weights splits across shards instead of filling one."""
    from tests import shard

    big = tmp_path / "test_big.py"
    big.write_text(
        "import pytest\n"
        f"@pytest.mark.parametrize('case', {list(range(400))})\n"
        "def test_listed(case): pass\n",
        encoding="utf-8",
    )
    files = ["tests/test_recorded.py", str(big)]
    # 0.1 seconds per recorded test.
    times = {"files": {"tests/test_recorded.py": [10.0, 100]}, "slow": {}}
    unrecorded = shard.unrecorded_seconds(files, times)
    assert unrecorded == {str(big): pytest.approx(40.0)}
    plan = shard.plan(files, 24, times, unrecorded)
    owners = [index for index, units in enumerate(plan) for unit in units if unit[1] == str(big)]
    assert len(owners) == math.ceil(40.0 / shard.CHUNK_SECONDS) == 10
    assert len(set(owners)) == len(owners)
    # Without an estimate the same file is one 1-second unit on one shard.
    assert sum(unit[1] == str(big) for units in shard.plan(files, 24, times) for unit in units) == 1


def test_an_unrecorded_test_file_weighs_at_least_the_default(tmp_path):
    """A small or unparsable new file still costs its import and collection time."""
    from tests import shard

    small = tmp_path / "test_small.py"
    small.write_text("def test_one(): pass\n", encoding="utf-8")
    broken = tmp_path / "test_broken.py"
    broken.write_text("def test_(:\n", encoding="utf-8")
    files = ["tests/test_recorded.py", str(small), str(broken)]
    times = {"files": {"tests/test_recorded.py": [10.0, 100]}, "slow": {}}
    assert shard.unrecorded_seconds(files, times) == {
        str(small): shard.UNKNOWN_FILE_SECONDS,
        str(broken): shard.UNKNOWN_FILE_SECONDS,
    }


def test_defined_tests_counts_functions_methods_and_literal_parametrize_cases(tmp_path):
    from tests import shard

    source = tmp_path / "test_counted.py"
    source.write_text(
        "import unittest\n"
        "import pytest\n"
        "CASES = [1, 2]\n"
        "def helper(): pass\n"
        "def test_plain(): pass\n"
        "async def test_async(): pass\n"
        "@pytest.mark.parametrize('x', [1, 2, 3])\n"
        "def test_three(x): pass\n"
        "@pytest.mark.parametrize('x', [1, 2])\n"
        "@pytest.mark.parametrize(argnames='y', argvalues=(1, 2))\n"
        "def test_grid(x, y): pass\n"
        "@pytest.mark.parametrize('x', CASES)\n"
        "def test_named(x): pass\n"
        "@pytest.fixture(params=['a', 'b', 'c'])\n"
        "def platform(request): return request.param\n"
        "def test_on_each_platform(platform): pass\n"
        "class Legacy(unittest.TestCase):\n"
        "    def test_legacy(self): pass\n"
        "@pytest.mark.parametrize('z', ['a', 'b'])\n"
        "class TestGroup:\n"
        "    def test_one(self, z): pass\n"
        "    def test_two(self, z):\n"
        "        def test_inner(): pass\n"
        "    def helper(self): pass\n"
        "class Helper:\n"
        "    def test_not_collected(self): pass\n"
        "class TestWithInit:\n"
        "    def __init__(self): pass\n"
        "    def test_skipped(self): pass\n"
        "class TestOptedOut:\n"
        "    __test__ = False\n"
        "    def test_skipped(self): pass\n"
        "@pytest.fixture(name='shell', params=[1, 2])\n"
        "def shell_fixture(request): return request.param\n"
        "def test_in_each_shell(*, shell): pass\n"
        "if True:\n"
        "    def test_guarded(): pass\n"
        "else:\n"
        "    def test_guarded(): pass\n"
        "@pytest.fixture\n"
        "def test_data(): return 1\n"
        "class Customized(unittest.TestCase):\n"
        "    def __init__(self, *args): super().__init__(*args)\n"
        "    def test_customized(self): pass\n"
        "class TestAnnotatedOptOut:\n"
        "    __test__: bool = False\n"
        "    def test_skipped(self): pass\n"
        "@pytest.mark.parametrize('platform', ['x', 'y'])\n"
        "def test_overrides_the_fixture(platform): pass\n"
        "@pytest.mark.parametrize('platform', ['x', 'y'])\n"
        "class TestOverriddenByClass:\n"
        "    def test_method(self, platform): pass\n"
        "def test_redefined(): pass\n"
        "def test_redefined(): pass\n"
        "def test_defaulted(platform=None): pass\n"
        "MORE = [*CASES, 3]\n"
        "@pytest.mark.parametrize('x', [*CASES, *MORE])\n"
        "def test_unpacked(x): pass\n"
        "GROWN = [1, 2]\n"
        "GROWN += [3]\n"
        "@pytest.mark.parametrize('x', GROWN)\n"
        "def test_grown(x): pass\n"
        "def test_replaced_in_branch(): pass\n"
        "if True:\n"
        "    @pytest.fixture\n"
        "    def test_replaced_in_branch(): return 1\n"
        "class TestWithNew:\n"
        "    def __new__(cls): return super().__new__(cls)\n"
        "    def test_skipped(self): pass\n"
        "EMPTY = []\n"
        "@pytest.mark.parametrize('x', [*CASES, *EMPTY])\n"
        "def test_with_empty(x): pass\n"
        "@pytest.fixture(params=[1, 2, 3])\n"
        "def mode(request): return request.param\n"
        "@pytest.fixture\n"
        "def mode(): return 0\n"
        "def test_redefined_fixture(mode): pass\n"
        "@pytest.fixture(params=[1, 2, 3])\n"
        "def flavor(request): return request.param\n"
        "def flavor(): return 0\n"
        "def test_rebound_fixture(flavor): pass\n"
        "import dataclasses\n"
        "@dataclasses.dataclass\n"
        "class TestGeneratedInit:\n"
        "    def test_skipped(self): pass\n"
        "class ParamsIgnored(unittest.TestCase):\n"
        "    @pytest.mark.parametrize('x', [1, 2])\n"
        "    def test_once(self, x=0): pass\n"
        "    class TestNotCollected:\n"
        "        def test_inner(self): pass\n"
        "try:\n"
        "    import tomllib\n"
        "except ImportError:\n"
        "    pass\n"
        "else:\n"
        "    def test_with_tomllib(): pass\n"
        "def test_assigned_away(): pass\n"
        "test_assigned_away = None\n"
        "SQUARES = [CASES * CASES for CASES in range(2)]\n"
        "class TestOwnCases:\n"
        "    CASES = [1, 2, 3]\n"
        "    @pytest.mark.parametrize('x', CASES)\n"
        "    def test_own(self, x): pass\n"
        "    class TestNested:\n"
        "        @pytest.mark.parametrize('x', CASES)\n"
        "        def test_module_cases(self, x): pass\n"
        "CASES: list[int]\n"
        "def test_deleted(): pass\n"
        "del test_deleted\n",
        encoding="utf-8",
    )
    # plain 1 + async 1 + three 3 + grid 4 + named 2 + fixture params 3 + TestCase 1
    # + class 2 methods x 2 cases + renamed keyword-only fixture 2 + one if/else branch 1
    # + try/else 1 + TestCase with __init__ 1 + parametrize overriding a params fixture 2
    # + class parametrize overriding it 2 + a redefined test 1 + a TestCase method once 1
    # + a defaulted argument, which no fixture fills, 1 + unpacked constants 2 + 3
    # + an extended constant 3 + an unpacked empty constant 2 + a fixture redefined without
    # params 1 + a fixture rebound to a plain function 1. A test assigned away counts none, and
    # a comprehension's own CASES leaves the module's sized. A class's own CASES 3 sizes its
    # methods, while a class nested in it sees the module's 2. A bare annotation leaves CASES
    # sized, and a deleted test counts none.
    assert shard.defined_tests(str(source)) == 48
    # A byte-order mark, as some Windows editors save, still parses.
    (tmp_path / "test_bom.py").write_bytes(b"\xef\xbb\xbf" + source.read_bytes())
    assert shard.defined_tests(str(tmp_path / "test_bom.py")) == 48
    # So does a coding line for another encoding, which import honors.
    (tmp_path / "test_latin1.py").write_bytes(
        "# -*- coding: latin-1 -*-\n# caf\u00e9\ndef test_one(): pass\n".encode("latin-1")
    )
    assert shard.defined_tests(str(tmp_path / "test_latin1.py")) == 1
    starred = tmp_path / "test_star_import.py"
    starred.write_text(
        "import pytest\n"
        "@pytest.fixture(params=[1, 2, 3])\n"
        "def digits(request): return request.param\n"
        "from string import *\n"
        "def test_after_it(digits): pass\n",
        encoding="utf-8",
    )
    # The star import rebinds the fixture to a plain string.
    assert shard.defined_tests(str(starred)) == 1
    long = tmp_path / "test_long_expression.py"
    long.write_text("TOTAL = " + " + ".join(["1"] * 9500) + "\ndef test_one(): pass\n")

    def count_from_a_deep_stack():
        frame, depth = sys._getframe(), 0
        while frame:
            frame, depth = frame.f_back, depth + 1

        # Each level goes through a builtin, which spends the parser's recursion budget too.
        def descend(levels):
            if not levels:
                return shard.defined_tests(str(long))
            return operator.call(descend, levels - 1)

        return descend((sys.getrecursionlimit() - depth - 60) // 2)

    def parses_on_a_fresh_thread():
        try:
            ast.parse(long.read_bytes())
        except (RecursionError, MemoryError):
            return False
        return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as fresh:
        parsable = fresh.submit(parses_on_a_fresh_thread).result()
    # The planning step and pytest's hook call this from stacks of different depths, so the
    # count can't depend on how deep the caller is. How deeply the parser can nest depends on the
    # Python build, so the count is one test where it parses at all and none where it doesn't.
    assert shard.defined_tests(str(long)) == count_from_a_deep_stack() == int(parsable)
    # Nesting past the parser's own stack is the same everywhere, and counts as none.
    complex_source = tmp_path / "test_too_complex.py"
    complex_source.write_text("x = " + "not " * 8000 + "y\ndef test_one(): pass\n")
    assert shard.defined_tests(str(complex_source)) == 0
    opted_out = tmp_path / "test_opted_out.py"
    opted_out.write_text(
        "__test__ = False\ndef test_a(): pass\nclass TestB:\n    def test_c(self): pass\n"
    )
    assert shard.defined_tests(str(opted_out)) == 0
    autouse = tmp_path / "test_autouse.py"
    autouse.write_text(
        "import unittest\n"
        "import pytest\n"
        "@pytest.fixture(autouse=True, params=['a', 'b'])\n"
        "def mode(request): return request.param\n"
        "def test_one(): pass\n"
        "def test_names_it(mode): pass\n"
        "class TestGroup:\n"
        "    def test_method(self): pass\n"
        "@pytest.mark.parametrize('mode', ['x', 'y', 'z'])\n"
        "def test_overrides_it(mode): pass\n"
        "class Legacy(unittest.TestCase):\n"
        "    def test_legacy(self): pass\n",
        encoding="utf-8",
    )
    # An autouse fixture's params multiply each pytest test once, named or not, unless
    # parametrize overrides it; a TestCase method runs once.
    assert shard.defined_tests(str(autouse)) == 3 * 2 + 3 + 1
    unsized = tmp_path / "test_unsized.py"
    # Each earlier literal holds more cases than pytest collects from the whole file, so a stale
    # length would break the upper bound.
    stale = repr(list(range(20)))
    unsized.write_text(
        "import pytest\n"
        f"REBOUND = {stale}\n"
        "REBOUND = list(range(2))\n"
        "@pytest.mark.parametrize('x', REBOUND)\n"
        "def test_rebound(x): pass\n"
        f"BRANCHED = {stale}\n"
        "if True:\n"
        "    BRANCHED = [1]\n"
        "@pytest.mark.parametrize('x', BRANCHED)\n"
        "def test_branched(x): pass\n"
        f"IMPORTED = {stale}\n"
        "from string import digits as IMPORTED\n"
        "@pytest.mark.parametrize('x', IMPORTED)\n"
        "def test_imported(x): pass\n"
        "@pytest.mark.parametrize('x', [*range(3)])\n"
        "def test_unpacked_call(x): pass\n"
        f"TUPLED = {stale}\n"
        "TUPLED, OTHER = [1], 0\n"
        "@pytest.mark.parametrize('x', TUPLED)\n"
        "def test_tupled(x): pass\n",
        encoding="utf-8",
    )
    # A list it can't size counts as at least one case, and never as more than pytest collects
    # (2 + 1 + 10 + 3 + 1).
    assert 5 <= shard.defined_tests(str(unsized)) <= 17
    with pytest.raises(OSError):
        shard.defined_tests(str(tmp_path / "test_missing.py"))
    (tmp_path / "test_broken.py").write_text("def test_(:\n", encoding="utf-8")
    assert shard.defined_tests(str(tmp_path / "test_broken.py")) == 0


@pytest.mark.parametrize("spec", ["0/4", "5/4", "x/4"])
def test_unit_shard_spec_rejects_bad_values(spec):
    from tests import shard

    with pytest.raises(ValueError):
        shard.parse(spec)


def _write_unit_shard_artifact(root, system, *, first_file_cases, first_file_collected):
    """Write one downloaded shard artifact that owns every unit file whole.

    The report claims the first file collected ``first_file_collected`` tests while its JUnit
    holds exactly ``first_file_cases``, so a defect under test can make the two disagree.
    """
    from tests import shard

    files = shard.test_files()
    directory = root / f"unit-shard-{system}-1"
    directory.mkdir(parents=True)
    collected = {}
    cases = []
    for path in files:
        module = Path(path).stem
        if path == files[0]:
            file_cases, count = first_file_cases, first_file_collected
        else:
            file_cases = [
                (f"tests.{module}", "test_0", 0.1),
                (f"tests.{module}", "test_1", 0.1),
            ]
            count = 2
        cases += file_cases
        collected[path] = count
    junit = (
        "<testsuite>"
        + "".join(
            f'<testcase classname="{classname}" name="{name}" time="{seconds}">'
            + "".join(outcome)
            + "</testcase>"
            for classname, name, seconds, *outcome in cases
        )
        + "</testsuite>"
    )
    (directory / "junit.xml").write_text(junit, encoding="utf-8")
    (directory / "shard-report.json").write_text(
        json.dumps(
            {
                "shard": "1/1",
                "units": [["chunk", path, 1, 1] for path in files],
                "collected": collected,
                "selected": sum(collected.values()),
            }
        ),
        encoding="utf-8",
    )


def _audit_unit_shards(tmp_path):
    """Run scripts/unit_test_times.py over tmp_path's shard artifacts; return the result."""
    script = Path(__file__).parent.parent / "scripts" / "unit_test_times.py"
    output = tmp_path / "unit_test_times.json"
    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path / "shards"), str(output)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return result, output


@pytest.mark.parametrize("retry", [False, True])
def test_unit_test_times_accepts_a_complete_shard_run(tmp_path, retry):
    """Each case counts once per shard, including retried class-qualified tests."""
    from tests import shard

    files = shard.test_files()
    first = Path(files[0])
    slow = round(shard.SLOW_SECONDS + 1, 2)
    # Every file collects two tests; the first file also holds a class-based slow test, to
    # prove the audit rebuilds its full nodeid from the JUnit classname.
    cases = [
        (f"tests.{first.stem}", "test_0", 0.1),
        (f"tests.{first.stem}", "test_1", 0.1),
        (f"tests.{first.stem}.TestRebuild", "test_slow", slow),
    ]
    if retry:
        # pytest-rerunfailures writes each attempt as its own case, the failed one first.
        cases.insert(2, (f"tests.{first.stem}.TestRebuild", "test_slow", slow + 5))
    for system in ("Linux", "Windows"):
        _write_unit_shard_artifact(
            tmp_path / "shards", system, first_file_cases=cases, first_file_collected=3
        )
    result, output = _audit_unit_shards(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    times = json.loads(output.read_text(encoding="utf-8"))
    assert sorted(times) == ["Linux", "Windows"]
    for system in ("Linux", "Windows"):
        assert sorted(times[system]["files"]) == files
        # A retried test weighs its last attempt, not the sum of its attempts.
        assert times[system]["slow"][f"{files[0]}::TestRebuild::test_slow"] == slow


def test_unit_test_times_adds_a_teardown_error_to_its_failed_call(tmp_path):
    """junitxml writes a teardown error after a failed call as a second case of the same test."""
    from tests import shard

    files = shard.test_files()
    first = Path(files[0])
    slow = round(shard.SLOW_SECONDS + 1, 2)
    test = f"tests.{first.stem}.TestRebuild"
    teardown = '<error message="failed on teardown with &quot;RuntimeError&quot;"/>'
    cases = [
        (f"tests.{first.stem}", "test_0", 0.1),
        # A teardown error after a passing call is one case holding the whole attempt.
        (f"tests.{first.stem}", "test_1", 0.1, teardown),
        # A bare retried attempt, then the last attempt: a failed call and its teardown error.
        (test, "test_slow", slow + 5),
        (test, "test_slow", slow - 1, '<failure message="assert False"/>'),
        (test, "test_slow", 1, teardown),
    ]
    for system in ("Linux", "Windows"):
        _write_unit_shard_artifact(
            tmp_path / "shards", system, first_file_cases=cases, first_file_collected=3
        )
    result, output = _audit_unit_shards(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    times = json.loads(output.read_text(encoding="utf-8"))
    for system in ("Linux", "Windows"):
        assert times[system]["slow"][f"{files[0]}::TestRebuild::test_slow"] == slow
        assert times[system]["files"][files[0]] == [pytest.approx(0.2 + slow), 3]


@pytest.mark.parametrize(
    "defect",
    ["a test ran twice", "a test never ran", "an OS never reported"],
)
def test_unit_test_times_rejects_incomplete_shard_runs(defect, tmp_path):
    """A duplicated test hiding a lost test, or a missing OS fails the coverage audit.

    A repeated test cannot hide a missing case even when the raw JUnit count matches collection.
    """
    from tests import shard

    files = shard.test_files()
    first = Path(files[0])
    if defect == "a test ran twice":
        cases = [
            (f"tests.{first.stem}", "test_0", 0.1),
            (f"tests.{first.stem}", "test_0", 0.1),
        ]
        collected = 2
    else:
        cases = [(f"tests.{first.stem}", "test_0", 0.1)]
        collected = 2
    _write_unit_shard_artifact(
        tmp_path / "shards", "Linux", first_file_cases=cases, first_file_collected=collected
    )
    if defect != "an OS never reported":
        _write_unit_shard_artifact(
            tmp_path / "shards",
            "Windows",
            first_file_cases=cases,
            first_file_collected=collected,
        )
    result, _ = _audit_unit_shards(tmp_path)
    # SystemExit reports its message on stderr, where CI's job log shows it.
    assert result.returncode != 0, result.stdout + result.stderr
    assert "::error::Unit shards did not cover the suite" in result.stderr
    if defect == "a test ran twice":
        assert f"Linux: {files[0]} ran 1 of 2 tests" in result.stderr
    elif defect == "a test never ran":
        assert f"Linux: {files[0]} ran 1 of 2 tests" in result.stderr
    else:
        assert "Windows: no unit shard artifacts" in result.stderr


WINDOWS_SHARD_TEST_LOAD_BUDGET_SECONDS = 190

LIVE_SHARD_LANES = (
    # (job, lane, agent, matrix os) for the integration lanes CI splits by test file and case.
    ("full", "full-claude", "claude", "windows-latest"),
    ("full", "full-claude", "claude", "ubuntu-22.04"),
    ("full-codex-windows", "full-codex", "codex", "windows-latest"),
    ("full", "full-codex", "codex", "ubuntu-22.04"),
    ("anthropic-mps", "anthropic-mps-claude", "claude", "windows-latest"),
    ("managed-smart", "managed-smart", "codex", "ubuntu-22.04"),
)


def _times_os(os_value):
    """The live_test_times.json system key for a workflow matrix ``os`` value."""
    return "Windows" if os_value == "windows-latest" else "Linux"


@pytest.mark.parametrize(("job_name", "lane", "agent", "os_value"), LIVE_SHARD_LANES)
def test_live_shards_run_every_case_exactly_once(job_name, lane, agent, os_value):
    from tests import live_shard, shard

    system = _times_os(os_value)
    jobs = _integration_jobs()
    times = live_shard.lane_times(lane, system)
    cases = sorted(_collect_integration_cases(_ci_marker_expression(jobs[job_name], agent)))
    assert cases
    files = sorted({shard.file_of(case) for case in cases})
    owners = []
    for index in range(1, times["shards"] + 1):
        units = live_shard.units_for(lane, f"{index}/{times['shards']}", files, system)
        owned = shard.owned_tests(units, cases, set(times["slow"]))
        owners.append([case for case, mine in zip(cases, owned, strict=True) if mine])
    # Every case of the lane runs in exactly one shard, whatever files CI collects on the lane.
    assert sorted(case for owned in owners for case in owned) == cases


@pytest.mark.parametrize(("lane", "os_value"), [(entry[1], entry[3]) for entry in LIVE_SHARD_LANES])
def test_live_shard_loads_stay_balanced(lane, os_value):
    from tests import live_shard, shard

    system = _times_os(os_value)
    times = live_shard.lane_times(lane, system)
    assert times["files"], "record fresh times from the live-test-times artifact"
    files = sorted(times["files"])
    total = times["shards"]
    plan = [
        live_shard.units_for(lane, f"{index}/{total}", files, system)
        for index in range(1, total + 1)
    ]
    units = sorted(unit for owned in plan for unit in owned)
    assert len(units) == len(set(units))
    weights = []
    for owned in plan:
        load = 0.0
        for unit in owned:
            if unit[0] == "test":
                load += times["slow"][unit[1]]
            else:
                slow = sum(v for k, v in times["slow"].items() if shard.file_of(k) == unit[1])
                load += max(times["files"].get(unit[1], [1.0])[0] - slow, 0.0) / unit[3]
        weights.append(load)
    assert max(weights) - min(weights) <= max(times["slow"].values()), weights
    if (lane, system) == ("full-claude", "Windows"):
        # Reserve 80 seconds of the 4.5-minute target for measured Windows setup.
        assert max(weights) <= WINDOWS_SHARD_TEST_LOAD_BUDGET_SECONDS, weights


@pytest.mark.parametrize(("job_name", "lane", "agent", "os_value"), LIVE_SHARD_LANES)
def test_live_shard_matrix_matches_the_recorded_shard_count(job_name, lane, agent, os_value):
    from tests import live_shard

    jobs = _integration_jobs()
    total = live_shard.lane_times(lane, _times_os(os_value))["shards"]
    matrix = (
        jobs[job_name]
        if job_name == "managed-smart"
        else "\n".join(
            leg
            for leg in jobs[job_name].split("          - os: ")[1:]
            if leg.startswith(f"{os_value}\n")
            and (job_name == "anthropic-mps" or f"            agent: {agent}\n" in leg)
            and "            smart_routing: true\n" not in leg
        )
    )
    legs = re.findall(r'(?m)^            shard: "(\d+)/(\d+)"$', matrix)
    assert legs, (job_name, os_value)
    assert sorted(legs, key=lambda leg: int(leg[0])) == [
        (str(index), str(total)) for index in range(1, total + 1)
    ]
    # Sharded lanes feed the spec to the shared runner step; every leg uploads its own artifact.
    assert "LIVE_SHARD: ${{ matrix.shard || '' }}" in jobs[job_name]
    if job_name == "full":
        assert "LIVE_SHARD_LANE: full-${{ matrix.agent }}" in jobs[job_name]
    else:
        assert f"LIVE_SHARD_LANE: {lane}" in jobs[job_name]
    assert "${{ matrix.shard && '-shard' || '' }}${{ matrix.shard_index || '' }}" in jobs[job_name]


LAUNCH_SHARD_LANE = "launch-opencode"


def test_e2e_launch_shards_own_every_recorded_case_once():
    """The recorded weights partition the lane: every case in exactly one shard.

    The live catalog parametrizes the per-model cases, so the suite cannot be collected
    offline; the in-CI proof is each shard leg's `tests.live_shard verify` step plus the
    `All agent tests` proof, and this pins the committed plan they rely on.
    """
    from tests import live_shard

    times = live_shard.lane_times(LAUNCH_SHARD_LANE, "Windows")
    assert times["files"], "record fresh times from the live-test-times artifact"
    files = sorted(times["files"])
    recorded = sorted(times["slow"])
    assert recorded, "the launch lane's cases are all slower than the chunk threshold"
    owners = []
    for index in range(1, times["shards"] + 1):
        units = live_shard.units_for(
            LAUNCH_SHARD_LANE, f"{index}/{times['shards']}", files, "Windows"
        )
        assert units, "every shard owns part of the lane"
        owners.append(units)
    units = [unit for owned in owners for unit in owned]
    assert len(units) == len(set(units))
    owned_cases = sorted(unit[1] for unit in units if unit[0] == "test")
    assert owned_cases == recorded
    # The cases too fast to schedule individually share the file's chunks; each chunk index
    # is owned exactly once.
    chunks = sorted((unit[1], unit[2], unit[3]) for unit in units if unit[0] == "chunk")
    total_chunks = {unit[2] for unit in chunks}
    assert len(total_chunks) == 1
    (count,) = total_chunks
    assert [unit[1] for unit in chunks] == list(range(1, count + 1))


def test_e2e_launch_shard_loads_stay_balanced():
    from tests import live_shard, shard

    lane = LAUNCH_SHARD_LANE
    times = live_shard.lane_times(lane, "Windows")
    files = sorted(times["files"])
    total = times["shards"]
    plan = [
        live_shard.units_for(lane, f"{index}/{total}", files, "Windows")
        for index in range(1, total + 1)
    ]
    units = sorted(unit for owned in plan for unit in owned)
    assert len(units) == len(set(units))
    weights = []
    for owned in plan:
        load = 0.0
        for unit in owned:
            if unit[0] == "test":
                load += times["slow"][unit[1]]
            else:
                slow = sum(v for k, v in times["slow"].items() if shard.file_of(k) == unit[1])
                load += max(times["files"].get(unit[1], [1.0])[0] - slow, 0.0) / unit[3]
        weights.append(load)
    assert max(weights) - min(weights) <= max(times["slow"].values()), weights
    # The three sampled runs spend up to 67 seconds outside these test cases.
    assert max(weights) <= WINDOWS_SHARD_TEST_LOAD_BUDGET_SECONDS, weights


def test_e2e_launch_shard_matrix_matches_the_recorded_shard_count():
    from tests import live_shard

    job = _workflow("ci.yml").split("\n  e2e-shards:\n", 1)[1].split("\n  e2e:\n", 1)[0]
    total = live_shard.lane_times(LAUNCH_SHARD_LANE, "Windows")["shards"]
    legs = re.findall(r"(?m)^            shard: (\d+)/(\d+)$", job)
    assert sorted(legs, key=lambda leg: int(leg[0])) == [
        (str(index), str(total)) for index in range(1, total + 1)
    ]
    # Only the Windows OpenCode leg splits; the plain single leg no longer runs.
    assert "os: windows-latest\n            group: opencode\n            shard: ''" in job
    # The shard legs target the lane's class directly and feed the spec to the conftest hook.
    assert "UG_E2E_SHARD: ${{ matrix.shard || '' }}" in job
    assert "UG_E2E_SHARD_LANE: ${{ matrix.shard_lane || '' }}" in job
    assert f"shard_lane: {LAUNCH_SHARD_LANE}" in job
    assert "target: tests/test_e2e.py::TestOpencodeLaunch" in job
    # Each leg proves it ran exactly its slice and uploads the evidence `All agent tests`
    # proves and records fresh times from.
    assert (
        'uv run --no-sync python -m tests.live_shard verify "$RUNNER_TEMP/e2e-shard-report.json" '
        '"$RUNNER_TEMP/junit.xml"' in job
    )
    assert (
        "name: e2e-launch-${{ matrix.group }}-${{ matrix.os }}-shard${{ matrix.shard_index }}"
        in job
    )


LAUNCH_CLASS = "tests/test_e2e.py::TestOpencodeLaunch"


def _launch_shard_evidence(tmp_path, owned, cases):
    junit = tmp_path / "junit.xml"
    body = "".join(
        f'<testcase classname="tests.test_e2e.TestOpencodeLaunch" name="{name}" time="1.0"/>'
        for name in cases
    )
    junit.write_text(JUNIT_CASE.format(count=len(cases), cases=body))
    report = {
        "lane": LAUNCH_SHARD_LANE,
        "os": "Windows",
        "shard": "1/2",
        "units": [],
        "files": {"tests/test_e2e.py": 12},
        "expected": {"tests/test_e2e.py": len(owned)},
        "owned": [f"{LAUNCH_CLASS}::{name}" for name in owned],
        "marker_deselected": {},
    }
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    return str(path), str(junit)


def test_live_shard_verify_accepts_the_owned_slice_and_ignores_reruns(tmp_path):
    from tests import live_shard

    live_shard.verify_shard(*_launch_shard_evidence(tmp_path, ["a", "b[x-y.z]"], ["a", "b[x-y.z]"]))
    # A rerun records the case again; it still counts once.
    live_shard.verify_shard(*_launch_shard_evidence(tmp_path, ["a", "b"], ["a", "a", "b"]))


@pytest.mark.parametrize(
    ("owned", "cases", "message"),
    [
        (["a", "b"], ["a"], f"did not run owned case {LAUNCH_CLASS}::b"),
        (["a", "b"], ["a", "b", "c"], f"ran case it does not own {LAUNCH_CLASS}::c"),
        # Same count, different cases: a leg that swapped in another shard's cases.
        (["a", "b"], ["c", "d"], f"did not run owned case {LAUNCH_CLASS}::a"),
        ([], ["a"], f"ran case it does not own {LAUNCH_CLASS}::a"),
    ],
)
def test_live_shard_verify_rejects_wrong_slices(tmp_path, owned, cases, message):
    from tests import live_shard

    with pytest.raises(SystemExit, match=re.escape(message)):
        live_shard.verify_shard(*_launch_shard_evidence(tmp_path, owned, cases))


def test_cuj_shards_run_every_case_exactly_once():
    from tests import live_shard, shard

    test = "test_cuj4_smart_routing.py"
    lane = f"cuj-{test}"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--confcutdir=tests/e2e_cuj",
            f"tests/e2e_cuj/{test}",
            "--collect-only",
            "-q",
        ],
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    cases = sorted(line for line in result.stdout.splitlines() if line.startswith("test_"))
    assert cases
    times = live_shard.lane_times(lane, "Linux")
    owners = []
    for index in range(1, times["shards"] + 1):
        units = live_shard.units_for(lane, f"{index}/{times['shards']}", [test], "Linux")
        owned = shard.owned_tests(units, cases, set(times["slow"]))
        owners.append([case for case, mine in zip(cases, owned, strict=True) if mine])
    assert sorted(case for owned in owners for case in owned) == cases


@pytest.mark.skipif(sys.platform == "win32", reason="the CUJ lanes run on Linux")
def test_cuj_shards_deselect_through_a_real_pytest_run(tmp_path):
    # Drive the real collection hooks: each shard keeps only its cases, writes its report, and
    # the shards together keep every case exactly once.
    skip = {"UCODE_TEST_WORKSPACE", "UG_TEST_SHARD", "UG_TEST_SHARD_REPORT", "PYTEST_ADDOPTS"}
    from tests import live_shard

    total = live_shard.lane_times("cuj-test_cuj4_smart_routing.py", "Linux")["shards"]
    shards = []
    for index in range(1, total + 1):
        report = tmp_path / f"shard-{index}.json"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-p",
                "no:cacheprovider",
                "--confcutdir=tests/e2e_cuj",
                "tests/e2e_cuj/test_cuj4_smart_routing.py",
                "--collect-only",
                "-q",
            ],
            cwd=Path(__file__).parent.parent,
            env={
                **{key: value for key, value in os.environ.items() if key not in skip},
                "UG_LIVE_SHARD": f"{index}/{total}",
                "UG_LIVE_SHARD_LANE": "cuj-test_cuj4_smart_routing.py",
                "UG_LIVE_SHARD_REPORT": str(report),
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        kept = {line for line in result.stdout.splitlines() if line.startswith("test_")}
        assert kept
        written = json.loads(report.read_text())
        assert written["shard"] == f"{index}/{total}"
        assert written["expected"]["test_cuj4_smart_routing.py"] == len(kept)
        shards.append(kept)
    assert len(set().union(*shards)) == sum(len(kept) for kept in shards)
    baseline = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "--confcutdir=tests/e2e_cuj",
            "tests/e2e_cuj/test_cuj4_smart_routing.py",
            "--collect-only",
            "-q",
        ],
        cwd=Path(__file__).parent.parent,
        env={key: value for key, value in os.environ.items() if key not in skip},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert set().union(*shards) == {
        line for line in baseline.stdout.splitlines() if line.startswith("test_")
    }


def test_run_integration_accepts_both_shard_flags():
    # The flags left the mutually exclusive group once (argparse: "not allowed with argument"),
    # which failed every Full journeys - Claude - Windows shard in 28 s.
    spec = importlib.util.spec_from_file_location(
        "run_integration", Path(__file__).parent.parent / "scripts/run_integration.py"
    )
    run_integration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run_integration)
    base = [
        "--claude-version",
        "2.1.290",
        "--python",
        "3.12",
        "--ug-version",
        "checkout",
        "--workspace",
        "https://example.databricks.com",
        "--profile",
        "ci",
    ]
    args = run_integration.arguments(base + ["--test-shard", "1/4", "--shard-lane", "full-claude"])
    assert args.test_shard == "1/4" and args.shard_lane == "full-claude"
    with pytest.raises(SystemExit):
        run_integration.arguments(base + ["--test-shard", "1/4"])


def test_live_shard_coverage_gate_downloads_every_shard_artifact():
    job = _workflow_job("live-shard-times", "cujs")
    for pattern in (
        "integration-full-*-windows-latest-shard*",
        "integration-full-*-ubuntu-22.04*shard*",
        "integration-anthropic-mps-claude-windows-latest-shard*",
        "e2e-cujs-*shard*",
        "integration-managed-codex-smart-routing-shard*",
    ):
        assert f"pattern: {pattern}" in job
    assert "python3 scripts/live_shard_times.py" in job
    # CI's launch shards are proven by `All agent tests`, the job that waits for them.
    assert "e2e-launch-" not in job
    agents = _workflow("ci.yml").split("\n  e2e:\n", 1)[1].split("\n  integration:\n", 1)[0]
    assert "needs: [security-gate, e2e-shards]" in agents
    assert "pattern: e2e-launch-*" in agents
    assert "python3 scripts/live_shard_times.py --launch" in agents
    gate = _workflow_job("cujs", "codex-desktop-macos")
    assert "live-shard-times" in re.search(r"(?m)^    needs: \[([^\]]+)\]$", gate).group(1)


JUNIT_CASE = (
    '<?xml version="1.0" encoding="utf-8"?><testsuite name="x" tests="{count}">{cases}</testsuite>'
)


def _fake_shard(root, name, report, cases):
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "shard-report.json").write_text(json.dumps(report), encoding="utf-8")
    body = "".join(
        f'<testcase classname="{classname}" name="{case}" time="{seconds}"/>'
        for classname, case, seconds in cases
    )
    (directory / "junit.xml").write_text(JUNIT_CASE.format(count=len(cases), cases=body))


def _fake_lane_artifacts(root, lane, system, total):
    """One case per shard: disjoint units, agreeing collected files, no marker drops."""
    for index in range(1, total + 1):
        _fake_shard(
            root,
            f"{lane}-{system}-shard{index}",
            {
                "lane": lane,
                "os": system,
                "shard": f"{index}/{total}",
                "units": [["test", f"test_x.py::c{index}"]],
                "files": {"test_x.py": total},
                "expected": {"test_x.py": 1},
                "marker_deselected": {},
            },
            [("test_x", f"c{index}", "3.0")],
        )


def test_live_shard_times_verifies_coverage_and_records(tmp_path):
    from tests import live_shard

    lanes = {
        (lane, system): shards
        for (lane, system), shards in live_shard.expected_shards().items()
        if not lane.startswith(live_shard.LAUNCH_LANE_PREFIX)
    }
    for (lane, system), total in sorted(lanes.items()):
        _fake_lane_artifacts(tmp_path, lane, system, total)
    recorded = tmp_path / "recorded.json"
    result = subprocess.run(
        [sys.executable, "scripts/live_shard_times.py", str(tmp_path), str(recorded)],
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    output = json.loads(recorded.read_text())
    assert set(output) == {lane for lane, _ in lanes}
    assert all(output[lane][system]["shards"] == total for (lane, system), total in lanes.items())

    def fake_record(total):
        return {
            "shards": total,
            "files": {"test_x.py": [round(3.0 * total, 2), total]},
            "slow": {f"test_x.py::c{index}": 3.0 for index in range(1, total + 1)},
        }

    assert output["full-claude"] == {
        system: fake_record(lanes[("full-claude", system)]) for system in ("Linux", "Windows")
    }
    # A shard that never uploaded its artifact fails the proof for its whole lane.
    shutil.rmtree(tmp_path / f"full-claude-Windows-shard{lanes[('full-claude', 'Windows')]}")
    result = subprocess.run(
        [sys.executable, "scripts/live_shard_times.py", str(tmp_path), str(recorded)],
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "full-claude/Windows: shard set is" in result.stderr + result.stdout


def _run_live_shard_times(*args):
    return subprocess.run(
        [sys.executable, "scripts/live_shard_times.py", *map(str, args)],
        cwd=Path(__file__).parent.parent,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_live_shard_times_counts_an_integration_retry_once(tmp_path):
    from tests import live_shard

    shards = tmp_path / "shards"
    for (lane, system), total in live_shard.expected_shards().items():
        if not lane.startswith(live_shard.LAUNCH_LANE_PREFIX):
            _fake_lane_artifacts(shards, lane, system, total)
    junit = shards / "full-claude-Windows-shard1" / "junit.xml"
    case = '<testcase classname="test_x" name="c1" time="3.0"/>'
    junit.write_text(JUNIT_CASE.format(count=2, cases=case * 2))
    result = _run_live_shard_times(shards, tmp_path / "recorded.json")
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = json.loads((tmp_path / "recorded.json").read_text())
    assert recorded["full-claude"]["Windows"]["slow"]["test_x.py::c1"] == 6.0
    # The same case in a different shard still fails coverage.
    junit = shards / "full-claude-Windows-shard2" / "junit.xml"
    junit.write_text(JUNIT_CASE.format(count=1, cases=case))
    result = _run_live_shard_times(shards, tmp_path / "recorded.json")
    assert result.returncode != 0
    assert "case test_x.py::c1 ran 2 times" in result.stdout + result.stderr


def test_live_shard_times_launch_proves_only_the_ci_launch_lanes(tmp_path):
    """`--launch` proves CI's launch lanes, which Integration's coverage no longer expects."""
    from tests import live_shard

    launch = {
        (lane, system): shards
        for (lane, system), shards in live_shard.expected_shards().items()
        if lane.startswith(live_shard.LAUNCH_LANE_PREFIX)
    }
    assert (LAUNCH_SHARD_LANE, "Windows") in launch
    for (lane, system), total in sorted(launch.items()):
        _fake_lane_artifacts(tmp_path / "shards", lane, system, total)
    recorded = tmp_path / "recorded.json"
    result = _run_live_shard_times("--launch", tmp_path / "shards", recorded)
    assert result.returncode == 0, result.stdout + result.stderr
    assert set(json.loads(recorded.read_text())) == {lane for lane, _ in launch}
    # Without --launch the same artifacts miss every Integration lane.
    result = _run_live_shard_times(tmp_path / "shards", recorded)
    assert result.returncode != 0
    assert "full-claude/Windows: no shard artifacts downloaded" in result.stdout + result.stderr


def test_live_shard_times_counts_a_rerun_once_but_not_a_case_in_two_shards(tmp_path):
    from tests import live_shard

    lane, system = LAUNCH_SHARD_LANE, "Windows"
    total = live_shard.lane_times(lane, system)["shards"]
    for index in range(1, total + 1):
        _fake_shard(
            tmp_path,
            f"{lane}-shard{index}",
            {
                "lane": lane,
                "os": system,
                "shard": f"{index}/{total}",
                "units": [["test", f"tests/test_e2e.py::T::c{index}"]],
                "files": {"tests/test_e2e.py": total},
                "expected": {"tests/test_e2e.py": 1},
                "marker_deselected": {},
            },
            # pytest-rerunfailures writes a rerun as a second testcase with the same name.
            [("tests.test_e2e.T", f"c{index}", "5.0")] * (2 if index == 1 else 1),
        )
    recorded = tmp_path / "recorded.json"
    result = _run_live_shard_times("--launch", tmp_path, recorded)
    assert result.returncode == 0, result.stdout + result.stderr
    slow = json.loads(recorded.read_text())[lane][system]["slow"]
    assert slow == {
        f"tests/test_e2e.py::T::c{index}": 10.0 if index == 1 else 5.0
        for index in range(1, total + 1)
    }
    # The second shard running the first shard's case still fails the proof.
    junit = tmp_path / f"{lane}-shard2" / "junit.xml"
    junit.write_text(
        JUNIT_CASE.format(
            count=1,
            cases='<testcase classname="tests.test_e2e.T" name="c1" time="5.0"/>',
        )
    )
    result = _run_live_shard_times("--launch", tmp_path, recorded)
    assert result.returncode != 0
    assert "case tests/test_e2e.py::T::c1 ran 2 times" in result.stdout + result.stderr


def test_checks_run_exactly_the_just_lint_commands():
    """`Checks` runs ruff and ty without just; the commands must not drift from `just lint`."""
    justfile = (Path(__file__).parent.parent / "justfile").read_text()
    checks = _workflow("ci.yml").split("\n  checks:\n", 1)[1].split("\n  unit-linux:\n", 1)[0]
    for recipe, command in (
        ("ruff-check", "ruff check src/ tests/"),
        ("ruff-format-check", "ruff format --check src/ tests/"),
        ("ty", "ty check src/"),
    ):
        assert f"{recipe}:\n    uv run {command}\n" in justfile, recipe
        assert f'"$VENV_BIN/{command.split()[0]}" {command.split(" ", 1)[1]}' in checks, recipe
    assert "lint: ruff-check ruff-format-check ty\n" in justfile


@pytest.mark.skipif(sys.platform == "win32", reason="required-tests runs on Linux")
@pytest.mark.parametrize("coverage", ["success", "skipped", "failure"])
def test_required_tests_requires_unit_shard_coverage(tmp_path, coverage):
    required = (
        _workflow("ci.yml").split("\n  required-tests:\n", 1)[1].split("\n  required-e2e:\n")[0]
    )
    script = required.split("        run: |", 1)[1].split("\n      - ", 1)[0]
    names = [
        "GATE_RESULT",
        "LINT_RESULT",
        "RESULT",
        "WINDOWS_RESULT",
        "PROVISIONING_RESULT",
        "VSCODE_EXTENSION_RESULT",
        "CURSOR_CLI_RESULT",
    ]
    env = {
        **os.environ,
        **dict.fromkeys(names, "success"),
        "COVERAGE_RESULT": coverage,
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_ENV": str(tmp_path / "env"),
        "BUDGET_PYTHON": sys.executable,
    }
    result = subprocess.run(
        ["/bin/bash", "-c", textwrap.dedent(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert (result.returncode == 0) is (coverage == "success"), result.stderr


def test_desktop_and_basic_lanes_run_independently():
    jobs = _integration_jobs()
    assert not re.search(r"(?m)^    needs:", jobs["codex-desktop-macos"])
    assert not re.search(r"(?m)^    needs:", jobs["codex-desktop-windows"])
    for name in ("codex-desktop-macos", "codex-desktop-windows", "managed-smart"):
        assert "    if: ${{ !cancelled() && " in jobs[name]
    assert "      max-parallel: 1\n" not in jobs["managed"]


def test_ci_runs_every_integration_lane_after_security_gate():
    workflow = _workflow("ci.yml")
    jobs = dict(re.findall(r"(?ms)^  ([a-z0-9-]+):\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)", workflow))
    required = jobs["integration"]
    assert "needs.security-gate.result == 'success'" in required
    assert "github.event_name != 'merge_group'" in required
    assert "secrets: inherit" in required
    assert "uses: ./.github/workflows/integration.yml" in required
    assert re.search(r"needs: \[?security-gate\b", required)
    assert "needs: [security-gate, e2e, integration]" in jobs["required-e2e"]


def test_integration_suite_holds_exactly_its_lanes():
    """Every lane runs in the one reusable workflow, so a PR run instantiates no
    mode-skipped twin rows and `e2e` waits on all of them.
    """
    expected = {
        "installation",
        "installation-windows",
        "cowork",
        "workspace",
        "smoke",
        "headless-windows",
        "full",
        "full-codex-windows",
        "codex-relay",
        "anthropic-mps",
        "anthropic-mps-copilot",
        "antigravity",
        "opencode",
        "copilot",
        "copilot-seat",
        "copilot-app",
        "vscode",
        "managed",
        "managed-smart",
        "managed-opencode",
        "dedicated-cuj-plan",
        "dedicated-cuj",
        "live-shard-times",
        "cujs",
        "codex-desktop-macos",
        "codex-desktop-windows",
        "codex-routing-macos",
        "codex-routing-windows",
    }
    integration = _integration_jobs()
    assert set(integration) == expected
    # The Cowork lanes moved into the shared cowork.yml; required CI and the Scheduled
    # Flaky Test Runs workflow are its only two callers.
    assert set(_cowork_jobs()) == {
        "cowork-inference-windows",
        "cowork-build-wheels",
        "cowork-inference-macos",
        "cowork-inference-staging",
    }
    # Nothing is mode-gated: no job can appear as a skipped twin.
    assert "inputs.mode" not in WORKFLOW.read_text()
    # The suite stays dispatchable, so every lane remains manually runnable.
    assert "workflow_dispatch:" in WORKFLOW.read_text()
    # The shared live steps are the one definition the workflow references.
    live = [name for name, job in integration.items() if LIVE_STEPS_USE in job]
    assert live and LIVE_STEPS.is_file()
    # Fork guards keep their parenthesized form.
    for name, job in integration.items():
        condition = re.search(r"(?m)^    if: (.*)$", job)
        if condition and FORK_GUARD in condition.group(1):
            assert condition.group(1) == f"${{{{ {FORK_GUARD} }}}}" or (
                f"({FORK_GUARD})" in condition.group(1)
            ), name
    assert _cujs_needs() == expected - {"cujs", "copilot-seat", "copilot-app"}


def test_promoted_lanes_start_alongside_their_required_siblings():
    """The lanes promoted from the advisory workflow start in the same parallel
    wave as their established siblings, not serially after them.

    Each promoted lane's `needs` and `if` must equal its sibling's, with no
    max-parallel or per-lane concurrency to hold it back.
    """
    jobs = _integration_jobs()
    siblings = {
        "anthropic-mps-copilot": "anthropic-mps",
        "opencode": "full",
        "copilot": "full",
        "vscode": "full",
        "managed-opencode": "managed",
    }
    for promoted, sibling in siblings.items():
        lane, model = jobs[promoted], jobs[sibling]
        assert _job_key(lane, "needs") == _job_key(model, "needs"), promoted
        assert _job_key(lane, "if") == _job_key(model, "if"), promoted
        assert "max-parallel:" not in lane, promoted
        assert "concurrency:" not in lane, promoted


def test_advisory_workflow_runs_the_flaky_tail_every_six_hours():
    """The two flakiest lanes live outside the required suite entirely.

    The advisory workflow runs the quarantined Claude Smart Router toggle
    journeys and the VS Code Windows leg on the default branch every six hours,
    never on PRs, and no required workflow calls or needs it: a red advisory run
    costs nothing on a PR while the failures stay visible on the schedule.
    """
    source = ADVISORY_WORKFLOW.read_text()
    trigger = source.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]
    assert "cron: '0 */6 * * *'" in trigger
    assert set(re.findall(r"(?m)^  ([a-z_]+):", trigger)) == {"schedule", "workflow_dispatch"}
    advisory = _advisory_jobs()
    assert set(advisory) == {"workspace", "claude-smart-router-toggles", "vscode-windows"}
    for name, job in advisory.items():
        assert LIVE_STEPS_USE in job or name == "workspace", name
        assert not re.search(r"(?m)^    continue-on-error:", job), name


def test_no_pr_triggered_workflow_selects_the_flaky_tail():
    """The flaky tail never runs on PRs.

    Every workflow with a pull_request, pull_request_target, merge_group or
    issue_comment trigger, and everything those reach through local reusable
    calls, must deselect advisory-marked cases and run no Windows VS Code leg:
    only the scheduled advisory workflow selects them.
    """
    workflows = {}
    for path in (Path(__file__).parent.parent / ".github/workflows").glob("*.yml"):
        source = path.read_text()
        if "\non:\n" not in source:
            # security-scan.yml reacts to finished CI runs; it runs no PR code.
            continue
        header = source.split("\njobs:\n", 1)[0]
        trigger = header.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]
        workflows[path.name] = {
            "pr": any(
                event in trigger
                for event in ("pull_request", "pull_request_target", "merge_group", "issue_comment")
            ),
            "calls": set(
                re.findall(r"(?m)^    uses: \./\.github/workflows/([a-z0-9-]+\.yml)", source)
            ),
            "source": source,
        }
    assert workflows

    # Forward closure: everything a PR-triggered workflow reaches through local
    # reusable calls also runs on those PR events.
    pr_reaching = {name for name, entry in workflows.items() if entry["pr"]}
    queue = list(pr_reaching)
    while queue:
        for call in workflows[queue.pop()]["calls"]:
            if call in workflows and call not in pr_reaching:
                pr_reaching.add(call)
                queue.append(call)
    # The PR callers and everything they reach, including the integration suite.
    assert {"ci.yml", "fork-integration.yml", "integration.yml"} <= pr_reaching
    # The advisory workflow has no PR-ish trigger and no caller; main's ci.yml
    # once called it, so its reusable call must not come back.
    assert workflows["integration-advisory.yml"]["pr"] is False
    assert "integration-advisory.yml" not in pr_reaching
    for caller in ("ci.yml", "fork-integration.yml", "integration.yml"):
        assert caller in workflows, caller
        assert (
            "uses: ./.github/workflows/integration-advisory.yml" not in workflows[caller]["source"]
        ), caller
    # The advisory exclusion is central, not per-selector: the runner applies it
    # to every -m expression that does not name the marker, so no PR-reaching
    # workflow may select the quarantined cases by naming it (test_advisory_cases_
    # stay_in_the_scheduled_advisory_workflow proves the composition).
    for name in sorted(pr_reaching):
        source = workflows[name]["source"]
        for marker in re.findall(r"(?m)^      TEST_MARKER: (.+)$", source) + re.findall(
            r"-- -m \"([^\"]+)\"", source
        ):
            assert not re.search(r"\badvisory\b", marker), (name, marker)
    for name in sorted(pr_reaching):
        for job_id, job in _jobs(name).items():
            if "AGENT: vscode" not in job and "live and vscode" not in job:
                continue
            # The name template may still compare against windows-latest; only a
            # Windows runner or matrix entry would actually run the leg.
            assert not re.search(r"(?m)^        os: .*windows-latest", job), (name, job_id)
            assert not re.search(r"(?m)^    runs-on: windows-latest", job), (name, job_id)


def test_live_composite_action_is_checked_out_after_budget_clock_starts():
    for name, job in _integration_jobs().items():
        if LIVE_STEPS_USE not in job:
            continue
        assert (
            job.index("- *budget-start")
            < job.index("- uses: actions/checkout@")
            < job.index(LIVE_STEPS_USE)
        ), name
        assert "ref: ${{ inputs.ref || github.sha }}" in job, name
        assert "persist-credentials: false" in job
        assert "fetch-depth: 0" in job
        # A pinned fork ref must not supply either shared action's step definitions.
        first_shared = (
            job.index("uses: ./.ug-ci-trusted/.github/actions/setup-copilot-app")
            if name == "copilot-app"
            else job.index(LIVE_STEPS_USE)
        )
        before = job[:first_shared].rstrip().rsplit("\n      - ", 2)
        if name == "copilot-app":
            assert before[-2].startswith(("&live-steps-checkout", "*live-steps-checkout")), name
        else:
            assert before[-1].startswith(("&live-steps-checkout", "*live-steps-checkout")), name
    # The scheduled advisory lanes carry no budget clock; they still check the
    # revision out twice before running the shared steps.
    for name, job in _advisory_jobs().items():
        if LIVE_STEPS_USE not in job:
            continue
        # The first lane defines the trusted-checkout anchor; later ones alias it.
        trusted = re.search(r"(?m)^      - [&*]live-steps-checkout$", job)
        assert trusted is not None, name
        assert (
            job.index("- uses: actions/checkout@") < trusted.start() < job.index(LIVE_STEPS_USE)
        ), name
        assert "ref: ${{ github.sha }}" in job
        assert "persist-credentials: false" in job
        assert "fetch-depth: 0" in job
    for path in (WORKFLOW, ADVISORY_WORKFLOW):
        checkout = path.read_text().split("- &live-steps-checkout\n", 1)[1]
        checkout = checkout.split("\n      - ", 1)[0]
        assert "uses: actions/checkout@" in checkout
        assert "ref: ${{ github.sha }}" in checkout
        assert "path: .ug-ci-trusted" in checkout
        assert "sparse-checkout: .github/actions" in checkout
        assert "persist-credentials: false" in checkout


def test_integration_dispatch_pins_every_tool_version():
    # The workflow's input defaults and env fallbacks must agree; a version bump
    # must land in both or a lane silently tests an old release.
    pins = {}
    source = WORKFLOW.read_text()
    triggers, rest = source.split("\npermissions:\n", 1)
    env = rest.split("\nenv:\n", 1)[1].split("\njobs:\n", 1)[0]
    for name, default in re.findall(
        r"(?m)^      ([a-z_]+):\n(?:        .*\n)*?        default: (.*)$", triggers
    ):
        pins.setdefault(name, set()).add(default.strip("'"))
    for name, default in re.findall(r"inputs\.([a-z_]+) \|\| '([^']*)' }}", env):
        pins.setdefault(name, set()).add(default)
    assert {"claude_version", "codex_version", "copilot_version", "opencode_version"} <= set(pins)
    assert {name: values for name, values in pins.items() if len(values) > 1} == {}
    # The scheduled advisory workflow pins the same versions the dispatch
    # defaults select, so a lane never silently tests an old release.
    advisory_env = ADVISORY_WORKFLOW.read_text().split("\nenv:\n", 1)[1].split("\njobs:\n", 1)[0]
    advisory_pins = {}
    for name, raw in re.findall(r"(?m)^  ([A-Z_]+): (.+)$", advisory_env):
        quoted = re.fullmatch(r"'([^']*)'", raw)
        advisory_pins[name] = quoted.group(1) if quoted else raw
    for env_name, input_name in (
        ("CLAUDE_VERSION", "claude_version"),
        ("COPILOT_VERSION", "copilot_version"),
        ("VSCODE_VERSION", "vscode_version"),
        ("ENTRY_POINT", "entry_point"),
        ("UG_VERSION", "ug_version"),
        ("PACKAGE_INDEX", "default_index"),
    ):
        assert advisory_pins[env_name] in pins[input_name], (env_name, pins[input_name])
    for env_name in ("NPM_REGISTRY", "EXPECTED_WORKSPACE"):
        match = re.search(rf"(?m)^  {env_name}: (.+)$", env)
        assert match is not None
        assert advisory_pins[env_name] == match.group(1), env_name


def test_manual_integration_dispatch_keeps_every_lane_input():
    workflow = WORKFLOW.read_text()
    # One dispatch runs every lane.
    for name in (
        "ug_version",
        "entry_point",
        "claude_version",
        "codex_version",
        "opencode_version",
        "copilot_version",
        "vscode_version",
        "dependency",
        "default_index",
    ):
        assert (
            f"      {name}:\n"
            in workflow.split("  workflow_dispatch:\n", 1)[1].split("\npermissions:", 1)[0]
        )


def test_macos_cowork_matrix_keeps_inference_before_each_isolated_capability():
    job = _cowork_jobs()["cowork-inference-macos"]
    assert "        check: [file, skill, mcp]\n" not in job
    # One leg per model source runs every check of that source sequentially,
    # named after the source per the #1906 plain-name convention.
    assert "name: Cowork desktop tasks · macOS · ${{ matrix.source.name }}\n" in job
    expected_checks = {
        "databricks": ["file", "skill", "mcp", "routing-on", "routing-off"],
        "anthropic-relay": ["file", "skill", "mcp"],
        "databricks-gpt": ["file"],
        "databricks-oss": ["file"],
    }
    sources = {entry["id"]: entry for entry in _cowork_input_default("macos_sources")}
    assert set(sources) == set(expected_checks)
    for source_id, checks in expected_checks.items():
        assert sources[source_id]["checks"] == checks
    inference = job.index("      - name: Configure and assert Cowork inference")
    # Every source folds the file check into its onboarding Desktop session, so
    # the inference step always runs the combined journey with startup and task budgets,
    # and each source's job ceiling covers the sum of its own step ceilings.
    check_ceilings = {"file": 19, "skill": 47, "mcp": 47, "routing-on": 53, "routing-off": 53}
    # Each source's job ceiling comes from its matrix entry (cowork.yml's input default).
    for source_id, checks in expected_checks.items():
        assert "file" in checks
        assert sources[source_id]["timeout"] >= 94 + sum(check_ceilings[check] for check in checks)
    inference_step = job.split("      - name: Configure and assert Cowork inference", 1)[1].split(
        "      - name: ", 1
    )[0]
    assert "timeout-minutes: 94" in inference_step
    assert "--capability inference-file\n" in inference_step
    assert "UG_COWORK_ROUTING_BOOTSTRAP" not in inference_step
    bootstrap = job.split("      - name: Configure routing bootstrap for this leg\n", 1)[1].split(
        "      - name: ", 1
    )[0]
    # CI bootstraps routing for the leg's checks; strict mode only when a routing
    # check is quarantined. Pass values through env rather than interpolating them.
    assert "COWORK_CHECKS: ${{ toJson(matrix.source.checks) }}" in bootstrap
    assert (
        "COWORK_ROUTING_QUARANTINED: ${{ steps.quarantine.outputs.routing-bootstrap }}" in bootstrap
    )
    assert 'case "$COWORK_CHECKS" in *routing-on*|*routing-off*' in bootstrap
    assert '[ "$COWORK_ROUTING_QUARANTINED" = true ]' in bootstrap
    for capability, name in (
        ("file", "file read"),
        ("skill", "skill execution"),
        ("mcp", "MCP web search"),
    ):
        start = job.index(f"      - name: Assert Cowork {name}\n")
        assert inference < start
        step = job[start:].split("      - name: ", 2)[1]
        assert (
            "        if: ${{ !cancelled() && steps.cowork-inference.outcome == 'success' && "
            f"contains(matrix.source.checks, '{capability}') && (inputs.strict != true || "
            f"steps.quarantine.outputs.{capability} == 'true') }}}}\n"
        ) in step
        if capability == "file":
            assert "macos-cowork-evidence/file/result.json" in step
        else:
            assert f"--capability {capability}\n" in step
        assert f"timeout-minutes: {check_ceilings[capability]}" in step
    for direction, capability in (("on", "routing-on"), ("off", "routing-off")):
        step = job.split(f"      - name: Assert Cowork global Smart Routing {direction}\n", 1)[
            1
        ].split("      - name: ", 1)[0]
        assert "steps.cowork-inference.outcome == 'success'" in step
        assert f"contains(matrix.source.checks, '{capability}')" in step
        assert f"--capability {capability}\n" in step
        assert "UG_COWORK_VERIFY_MODEL: system.ai.claude-sonnet-4-6" in step
        assert f"timeout-minutes: {check_ceilings[capability]}" in step
    # The off check starts from routing enabled, as its standalone leg did.
    off = job.split("      - name: Assert Cowork global Smart Routing off\n", 1)[1]
    assert "cowork-smart-routing on\n" in off.split("      - name: ", 1)[0]
    # The MCP policy lasts for the shared process and is restored after Desktop exits.
    routing_off_end = job.index("      - name: Assert Cowork global Smart Routing off\n")
    mcp_start = job.index("      - name: Assert Cowork MCP web search\n")
    assert routing_off_end < mcp_start
    # A failing check does not hide the others: every check step runs after
    # an earlier sibling failure and still fails the job on its own result.
    assert job.count("if: ${{ !cancelled() && steps.cowork-inference.outcome == 'success'") == 5
    # Exactly one probe run per capability: the folded onboarding+file journey,
    # then one terminal session per remaining check.
    for capability in ("inference-file", "skill", "mcp", "routing-on", "routing-off"):
        assert job.count(f"--capability {capability}\n") == 1
    # The artifact name is pinned by test_cowork_ci_covers_each_claude_model_source.
    restore = job.split("      - name: Restore Cowork MCP policy\n", 1)[1].split(
        "      - name: ", 1
    )[0]
    assert "if: always()" in restore
    assert "UG_COWORK_REUSE_DESKTOP: true" in job
    finish = job.split("      - name: Verify and finish the shared Desktop session\n", 1)[1].split(
        "      - name: ", 1
    )[0]
    assert "if: always()" in finish
    assert "--finish-session" in finish
    assert job.index("--finish-session") < job.index("      - name: Stop desktop processes")
    assert "steps.cowork-stop.outcome" in restore
    assert restore.index("steps.cowork-stop.outcome") < restore.index("desktop-policy.py restore")
    assert "BUDGET_JOB_NAME: Cowork desktop tasks · macOS · ${{ matrix.source.name }}\n" in job
    # Each source's job ceiling covers the sum of its own check steps.
    assert "timeout-minutes: ${{ matrix.source.timeout }}\n" in job


def test_macos_cowork_caches_only_dependency_state_before_checkout_install():
    job = _cowork_jobs()["cowork-inference-macos"]
    cli_restore = job.index("      - name: Restore pinned Claude CLI\n")
    cli_install = job.index("      - name: Install pinned Claude CLI\n")
    cli_save = job.index("      - name: Save pinned Claude CLI\n")
    runtime_restore = job.index("      - name: Restore desktop runtime dependencies\n")
    runtime_install = job.index("      - name: Install desktop runtime dependencies\n")
    runtime_save = job.index("      - name: Save desktop runtime dependencies\n")
    checkout_install = job.index("      - name: Install UG checkout\n")
    inference = job.index("      - name: Configure and assert Cowork inference")
    assert cli_restore < cli_install < cli_save < inference
    assert runtime_restore < runtime_install < runtime_save < checkout_install < inference
    checkout_step = job.split("      - name: Install UG checkout\n", 1)[1].split(
        "      - name: ", 1
    )[0]
    assert (
        "COWORK_RUNTIME_CACHE_HIT: ${{ steps.cowork-runtime-cache.outputs.cache-hit }}"
        in checkout_step
    )
    for name in ("Restore pinned Claude CLI", "Restore desktop runtime dependencies"):
        step = job.split(f"      - name: {name}\n", 1)[1].split("      - name: ", 1)[0]
        assert "inputs.ref == ''" in step
        assert "actions/cache/restore@" in step
    for name in ("Save pinned Claude CLI", "Save desktop runtime dependencies"):
        step = job.split(f"      - name: {name}\n", 1)[1].split("      - name: ", 1)[0]
        assert "github.event_name == 'schedule'" in step
        assert "github.ref == 'refs/heads/main'" in step
        assert "inputs.ref == ''" in step
        assert "actions/cache/save@" in step
    assert "hashFiles('pyproject.toml', 'uv.lock')" in job
    assert "steps.python.outputs.python-version" in job
    assert "runner.os" in job and "runner.arch" in job
    # The cached venv must hold exactly the locked dependency set, so a restored
    # venv matches what an uncached run installs from the same uv.lock.
    runtime_install_step = job.split("      - name: Install desktop runtime dependencies\n", 1)[
        1
    ].split("      - name: ", 1)[0]
    assert (
        '"$RUNNER_TEMP/macos-desktop-runtime/bin/uv" export '
        "--frozen --no-dev --no-emit-project --no-hashes "
        '-o "$RUNNER_TEMP/cowork-requirements.txt"' in runtime_install_step
    )
    assert '-r "$RUNNER_TEMP/cowork-requirements.txt"' in runtime_install_step
    # A restored runtime must also support an isolated checkout build without DNS.
    wheels = _cowork_jobs()["cowork-build-wheels"]
    assert "group: databricks-protected-runner-group" in wheels
    assert "--only-binary=:all:" in wheels
    assert "--platform macosx_10_13_x86_64 --python-version 3.12" in wheels
    assert "needs: [cowork-build-wheels]" in job
    restore_wheels = job.split("      - name: Restore build dependency wheels\n", 1)[1].split(
        "      - name: ", 1
    )[0]
    assert (
        "name: cowork-macos-build-wheels" in wheels
        and "name: cowork-macos-build-wheels" in restore_wheels
    )
    assert "path: ${{ runner.temp }}/macos-desktop-runtime/build-wheels" in restore_wheels
    assert job.index("Restore build dependency wheels") < runtime_save
    project = tomllib.loads((Path(__file__).parent.parent / "pyproject.toml").read_text())
    for requirement in project["build-system"]["requires"]:
        assert requirement in wheels
    installer = (
        Path(__file__).parent.parent / "scripts/cowork-inference/macos/install-dependencies.sh"
    ).read_text()
    assert '--no-index --find-links "$runtime/build-wheels" --no-deps .' in installer
    assert "--no-build-isolation" not in installer
    assert job.count("key: cowork-runtime-v3-") == 2
    desktop = (
        Path(__file__).parent.parent / "scripts/cowork-inference/macos/install-desktop.sh"
    ).read_text()
    assert "/usr/bin/codesign --verify --deep --strict" in desktop
    assert "/usr/sbin/spctl --assess" in desktop


def test_macos_cowork_setup_reuses_exact_trusted_caches():
    job = _cowork_jobs()["cowork-inference-macos"]
    assert job.index("Restore pinned Node") < job.index("Discard partial Node")
    assert job.index("Discard partial Node") < job.index("node: 'true'")
    assert "steps.cowork-node-cache.outputs.cache-matched-key != ''" in job
    assert "key: cowork-node-${{ runner.os }}-${{ runner.arch }}-22.19.0" in job
    assert "${{ runner.tool_cache }}/node/22.19.0" in job
    node_save = job.split("      - name: Save pinned Node\n", 1)[1].split("      - name: ", 1)[0]
    assert "github.event_name == 'schedule'" in node_save
    assert "github.ref == 'refs/heads/main'" in node_save
    assert "inputs.ref == ''" in node_save
    assert job.count("pip install --disable-pip-version-check uv==0.13.5") == 1
    assert job.index("Restore legacy desktop runtime") < job.index(
        "Install desktop runtime dependencies"
    )
    assert "steps.cowork-runtime-legacy-cache.outputs.cache-hit != 'true'" in job
    assert (
        "LEGACY_RUNTIME_CACHE_HIT: ${{ steps.cowork-runtime-legacy-cache.outputs.cache-hit }}"
        in job
    )
    assert job.index("Discard partial desktop runtime") < job.index(
        "Restore legacy desktop runtime"
    )
    assert job.index("Discard partial legacy runtime") < job.index(
        "Install desktop runtime dependencies"
    )
    assert "steps.cowork-runtime-cache.outputs.cache-matched-key != ''" in job
    assert "steps.cowork-runtime-legacy-cache.outputs.cache-matched-key != ''" in job
    assert job.index("Restore verified Claude app") < job.index("Discard partial Claude app")
    assert job.index("Discard partial Claude app") < job.index("Restore pinned Claude archive")
    archive_restore = job.split("      - name: Restore pinned Claude archive\n", 1)[1].split(
        "      - name: ", 1
    )[0]
    assert "actions/cache/restore@" in archive_restore
    archive_save = job.split("      - name: Save pinned Claude archive\n", 1)[1].split(
        "      - name: ", 1
    )[0]
    assert "actions/cache/save@" in archive_save
    assert "github.event_name == 'schedule'" in archive_save
    assert "github.ref == 'refs/heads/main'" in archive_save
    assert "inputs.ref == ''" in archive_save
    assert job.index("Install and verify Claude Desktop") < job.index("Save pinned Claude archive")
    assert "steps.cowork-app-cache.outputs.cache-matched-key != ''" in job
    assert "steps.cowork-app-cache.outputs.cache-hit != 'true'" in job
    assert job.index("Install and verify Claude Desktop") < job.index("Save verified Claude app")
    app_save = job.split("      - name: Save verified Claude app\n", 1)[1].split(
        "      - name: ", 1
    )[0]
    assert "github.event_name == 'schedule'" in app_save
    assert "github.ref == 'refs/heads/main'" in app_save
    assert "inputs.ref == ''" in app_save
    assert "env.CLAUDE_DESKTOP_MACOS_SHA256" in app_save
    assert "hashFiles('scripts/cowork-inference/macos/install-desktop.sh')" in app_save
    dependencies = (
        Path(__file__).parent.parent / "scripts/cowork-inference/macos/install-dependencies.sh"
    ).read_text()
    assert "--require-hashes" in dependencies
    assert "pip install --disable-pip-version-check uv==0.13.5" not in dependencies


def test_macos_cowork_reinstalls_an_unverifiable_app_cache():
    installer = (
        Path(__file__).parent.parent / "scripts/cowork-inference/macos/install-desktop.sh"
    ).read_text()
    cache_branch, rest = installer.split('if [ "${COWORK_VERIFIED_APP_CACHE_HIT:-}"', 1)[1].split(
        "\nelse\n", 1
    )
    assert cache_branch.count("&&") == 2
    assert "/usr/bin/codesign --verify --deep --strict /Applications/Claude.app" in cache_branch
    # A restored app must also pass Gatekeeper assessment to be trusted.
    assert "/usr/sbin/spctl --assess --type execute /Applications/Claude.app; then" in cache_branch
    reinstall, verify = rest.split("\nfi\n", 1)
    assert (
        reinstall.index("shasum -a 256 --check")
        < reinstall.index("rm -rf /Applications/Claude.app")
        < reinstall.index("/usr/bin/ditto -x -k")
    )
    for check in (
        "/usr/bin/codesign --verify --deep --strict",
        "TeamIdentifier=Q6L2SF6YDW",
        "/usr/sbin/spctl --assess",
        'test "$(cat "$evidence/version.txt")" = 4.23118.0',
    ):
        assert check in verify


@pytest.mark.parametrize(
    "name",
    [
        "DATABRICKS_CLIENT_SECRET",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "UG_CUJ_SP_CLIENT_SECRET",
        "UG_BUDGET_CUJ_SP_CLIENT_SECRET",
        "MDM_E2E_PROVISION_CLIENT_SECRET",
        "MDM_E2E_CALLER_CLIENT_SECRET",
        "UG_BENCH_CLIENT_SECRET",
        "SLACK_WEBHOOK",
        "UG_COWORK_PAT",
        "UG_INTEGRATION_ISSUER_BEARER",
        "CODEX_OAUTH_TOKEN",
        "E2E_ADMIN_SP_CLIENT_SECRET",
        "UG_ANTHROPIC_MPS_CLIENT_SECRET",
        "UG_CLI_REVIEW_BOT_SP_CLIENT_SECRET",
        "SLACK_WEBHOOK_UG_CODING_AGENTS_POD",
    ],
)
def test_session_artifacts_redact_workflow_credentials(tmp_path, monkeypatch, name):
    root, project = tmp_path / "session", tmp_path / "project"
    root.mkdir()
    project.mkdir()
    session = UserSession(root, project, Path(sys.executable), tmp_path / "artifacts")
    monkeypatch.setenv(name, "outer-fixture-credential")
    session.env[name] = "session-fixture-credential"

    session.record(
        "evidence.json", {"message": "outer-fixture-credential session-fixture-credential"}
    )
    assert json.loads((session.artifacts / "evidence.json").read_text()) == {
        "message": "<redacted> <redacted>"
    }


def test_session_artifacts_redact_overlapping_and_json_escaped_credentials(tmp_path, monkeypatch):
    root, project = tmp_path / "session", tmp_path / "project"
    root.mkdir()
    project.mkdir()
    session = UserSession(root, project, Path(sys.executable), tmp_path / "artifacts")
    monkeypatch.setenv("DATABRICKS_BEARER", "abc")
    monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", 'abc"long\\value')
    session.record("evidence.json", {"message": 'abc"long\\value abc'})
    assert json.loads((session.artifacts / "evidence.json").read_text()) == {
        "message": "<redacted> <redacted>"
    }


def test_session_artifacts_never_name_an_unannounced_model(tmp_path):
    root, project = tmp_path / "session", tmp_path / "project"
    root.mkdir()
    project.mkdir()
    session = UserSession(root, project, Path(sys.executable), tmp_path / "artifacts")
    state = {
        "workspaces": {
            "w": {
                "copilot_catalog": {"models": ["system.ai.secret-thing-9", "system.ai.grok-4-7"]},
                "mcp_servers": ["system.ai.web_search"],
            }
        }
    }
    path = session.home / ".ucode/state.json"
    path.parent.mkdir()
    path.write_text(json.dumps(state))
    text = "system.ai.secret-thing-9, Secret Thing 9, secret-thing-9.json"
    kept = "system.ai.grok-4-7, system.ai.web_search, secret-thing-90"

    assert session.redact(f"{text}; {kept}") == f"<model>, <model>, <model>.json; {kept}"
    path.unlink()
    session.record("evidence.json", {"message": text})
    assert "hing" not in (session.artifacts / "evidence.json").read_text()


def test_evidence_folder_never_names_an_unannounced_model(tmp_path):
    def desktop(name):
        return ".".join("".join(f"{ord(c):03d}" for c in part) for part in name.split("."))

    hidden = ["system.ai.secret-thing-9", desktop("system.ai.secret-thing-9"), "Secret Thing 9"]
    kept = ["system.ai.grok-4-7", desktop("system.ai.grok-4-7"), "system.ai.web_search"]
    (tmp_path / "nested").mkdir()
    (tmp_path / "task.json").write_text(json.dumps(hidden[:1]))
    (tmp_path / "nested/ui.log").write_bytes("\n".join(hidden[1:] + kept).encode() + b"\xff")
    (tmp_path / "screen.png").write_bytes(b"image")

    assert model_names.clean(tmp_path) == (2, 1)
    assert json.loads((tmp_path / "task.json").read_text()) == ["<model>"]
    log = (tmp_path / "nested/ui.log").read_bytes()
    assert log == "\n".join(["<model>", "<model>", *kept]).encode() + b"\xff"
    assert not (tmp_path / "screen.png").exists()


@pytest.mark.parametrize("name", ["secretmodel", "secret-thing-9", "secret.thing"])
def test_unannounced_model_is_hidden_with_and_without_its_prefix(name):
    assert model_names.hide(f"system.ai.{name}, {name}") == "<model>, <model>"


@pytest.mark.parametrize("prefix", ["", "1a2b3c4-", "1a2b3c4d-"])
@pytest.mark.parametrize("encoded", [False, True])
def test_unannounced_model_is_hidden_behind_claudes_alias(prefix, encoded):
    model = "system.ai.secret-thing-9"
    if encoded:
        model = ".".join("".join(f"{ord(c):03d}" for c in part) for part in model.split("."))
    alias = f"anthropic-aigw-{prefix}"
    assert model_names.hide(f"{alias}{model}[1m]") == f"{alias}<model>[1m]"
    public = f"{alias}system.ai.grok-4-7[1m]"
    assert model_names.hide(public) == public


def test_evidence_folder_without_unannounced_models_is_unchanged(tmp_path):
    public = "system.ai.grok-4-7 system.ai.claude system.ai.github system.ai.web_search"
    (tmp_path / "task.json").write_text(public)
    (tmp_path / "screen.png").write_bytes(b"image")
    assert model_names.clean(tmp_path) == (0, 0)
    assert (tmp_path / "task.json").read_text() == public
    assert (tmp_path / "screen.png").exists()


def test_failure_report_never_names_an_unannounced_model():
    report = SimpleNamespace(
        longrepr="assert ['system.ai.secret-thing-9'] == ['system.ai.grok-4-7']",
        sections=[("Captured stdout call", "system.ai.secret-thing-9")],
    )
    model_names.hide_in_report(report)
    assert report.longrepr == "assert ['<model>'] == ['system.ai.grok-4-7']"
    assert report.sections == [("Captured stdout call", "<model>")]


def test_name_spelled_out_in_one_part_of_a_report_is_hidden_in_every_part():
    report = SimpleNamespace(
        longrepr="system.ai.secret-thing-9 failed",
        sections=[("out", "secret-thing-9, system.ai.other-secret"), ("err", "other-secret")],
    )
    model_names.hide_in_report(report)
    assert report.longrepr == "<model> failed"
    assert report.sections == [("out", "<model>, <model>"), ("err", "<model>")]


def test_skipped_report_keeps_the_shape_pytest_unpacks():
    skipped = ("tests/test_x.py", 7, "Skipped: system.ai.secret-thing-9 isn't offered")
    report = SimpleNamespace(longrepr=skipped, sections=[])
    model_names.hide_in_report(report)
    assert report.longrepr == ("tests/test_x.py", 7, "Skipped: <model> isn't offered")


def test_model_listings_are_saved_as_a_count_and_the_test_models(tmp_path):
    root, project = tmp_path / "session", tmp_path / "project"
    root.mkdir()
    project.mkdir()
    session = UserSession(root, project, Path(sys.executable), tmp_path / "artifacts")
    session.record_models("listing", [CLAUDE_TEST_MODEL, "system.ai.claude-secret-9"])
    assert json.loads((session.artifacts / "listing.json").read_text()) == {
        "count": 2,
        "test_models": [CLAUDE_TEST_MODEL],
    }
    line = json.dumps(
        {"id": 2, "result": {"data": [{"model": "gpt-secret-9"}], "nextCursor": None}}
    )
    assert json.loads(_without_models(json.loads(line), line)) == {
        "id": 2,
        "result": {"data": "1 models", "nextCursor": None},
    }


def test_staging_cowork_reuses_only_trusted_setup_and_keeps_checkout_fresh():
    job = _cowork_jobs()["cowork-inference-staging"]
    for name in (
        "Restore staging desktop runtime dependencies",
        "Restore staging pinned Claude CLI",
        "Save staging desktop runtime dependencies",
        "Save staging pinned Claude CLI",
    ):
        step = job.split(f"      - name: {name}\n", 1)[1].split("      - name: ", 1)[0]
        assert "inputs.ref == ''" in step
        # The restore/save split matters: plain actions/cache adds an implicit post-job
        # save, which on PRs would persist whatever the leg resolved.
        action = "actions/cache/restore@" if name.startswith("Restore") else "actions/cache/save@"
        assert f"uses: {action}" in step
    # Save steps are pinned to the exact trusted-main condition; an OR'ed pull_request
    # arm would let a PR save a cache every later PR restores.
    for name in ("Save staging desktop runtime dependencies", "Save staging pinned Claude CLI"):
        step = job.split(f"      - name: {name}\n", 1)[1].split("      - name: ", 1)[0]
        cache_id = "staging-runtime-cache" if "runtime" in name else "staging-cli-cache"
        condition = step.split("        if: ", 1)[1].split("\n", 1)[0]
        assert condition == (
            "${{ github.event_name == 'schedule' && github.ref == 'refs/heads/main' "
            "&& inputs.ref == '' && steps." + cache_id + ".outputs.cache-hit != 'true' }}"
        )
    # Restore and save must share one key and one path, or main saves a cache PRs never
    # restore, or restore to the wrong place.
    cache_facts = {}
    for name in (
        ("Restore staging desktop runtime dependencies", "runtime"),
        ("Save staging desktop runtime dependencies", "runtime"),
        ("Restore staging pinned Claude CLI", "cli"),
        ("Save staging pinned Claude CLI", "cli"),
    ):
        step = job.split(f"      - name: {name[0]}\n", 1)[1].split("      - name: ", 1)[0]
        cache_facts.setdefault(name[1], []).append(
            (
                step.split("key: ", 1)[1].split("\n", 1)[0],
                step.split("path: ", 1)[1].split("\n", 1)[0],
            )
        )
    for facts in cache_facts.values():
        assert len(set(facts)) == 1
    runtime = job.split("      - name: Restore staging desktop runtime dependencies\n", 1)[1].split(
        "      - name: ", 1
    )[0]
    assert "hashFiles('pyproject.toml', 'uv.lock')" in runtime
    # The cached venv must match uv.lock, not a fresh resolution of the pyproject ranges.
    install = job.split("      - name: Install staging desktop runtime dependencies\n", 1)[1].split(
        "      - name: ", 1
    )[0]
    assert "uv export --frozen" in install
    # The pinned CLI version has one source: the workflow's repo-level CLAUDE_VERSION.
    # Reject any hardcoded spec or cache directory, not just this version's literal.
    assert not re.search(r"claude-code@\d", job)
    assert not re.search(r"cowork-claude-\d", job)
    assert "cowork-claude-${{ env.CLAUDE_VERSION }}" in job
    dependencies = (
        Path(__file__).parent.parent / "scripts/cowork-inference/install-dependencies.ps1"
    ).read_text()
    assert not re.search(r"claude-code@\d", dependencies)
    assert not re.search(r"cowork-claude-\d", dependencies)
    # An unset CLAUDE_VERSION must fail loudly, not let npm resolve latest.
    assert "CLAUDE_VERSION is required" in dependencies
    assert "$env:CLAUDE_VERSION" in dependencies
    assert "--no-deps" in dependencies
    # The splatted arg list must stay an array: a bare if unrolls @('--no-deps') to a
    # string, and splatting a string passes its characters, so pip sees '-'.
    assert "$pipArgs = @(if ($CachedDependencies)" in dependencies
    assert job.index("name: Save staging desktop runtime dependencies") < job.index(
        "name: Install Claude Desktop and the checkout"
    )
    setup = job.split("      - name: Install Claude Desktop and the checkout\n", 1)[1].split(
        "      - name: ", 1
    )[0]
    assert "Start-Job" in setup
    assert "install-dependencies.ps1 -CachedDependencies" in setup
    assert "Receive-Job" in setup
    assert "download-desktop.ps1" in setup


def test_staging_cowork_onboards_each_leg_without_repeating_inference():
    job = _cowork_jobs()["cowork-inference-staging"]
    assert "if ($env:UG_COWORK_TASK -ne 'skill') { $inferenceArgs += '-OnboardingOnly' }" in job
    inference = (
        Path(__file__).parent.parent / "scripts/cowork-inference/test-inference.ps1"
    ).read_text()
    assert "[switch]$OnboardingOnly" in inference
    assert "if ($OnboardingOnly) {" in inference
    assert inference.index("$report.coworkActivated = $true") < inference.index(
        "if ($OnboardingOnly) {"
    )
    assert inference.index("if ($OnboardingOnly) {") < inference.index(
        "$report.responseAsserted = $true"
    )
    # Onboarding-only legs must let Desktop persist the completed first-launch flow
    # before the finally block force-kills it; test-task cannot clear a welcome screen.
    branches = inference.split("if ($OnboardingOnly) {", 1)[1]
    onboarding, full_inference = branches.split("} else {", 1)
    assert "Write your prompt to Claude" in onboarding
    assert "$report.onboardingCompleted = $true" in onboarding
    # The functional task must not be the one that cold-boots the VM: Desktop's native
    # startup recovery quits and discards whichever task triggered the boot.
    assert onboarding.index("$report.onboardingCompleted = $true") < onboarding.index(
        "Invoke-CoworkVmWarmup"
    )
    warmup = inference.split("function Invoke-CoworkVmWarmup {", 1)[1].split("\n}\n", 1)[0]
    assert "Test-CoworkVmStartupFailed" in warmup
    assert "if ($attempt -ge 2) { throw" in warmup
    full_inference = full_inference.split("\n} catch {", 1)[0]
    assert "Test-CoworkVmReady" in full_inference
    assert "if ($report.responseAsserted -and $report.vmReady) { break }" in full_inference
    assert "if (-not $report.vmReady) { throw" in full_inference


def test_macos_cowork_evidence_upload_runs_after_probe_failure():
    upload = _cowork_jobs()["cowork-inference-macos"].split(
        "      - name: Upload Cowork inference evidence\n", 1
    )[1]
    assert "if: ${{ always() && " in upload.split("      - *budget-check", 1)[0]
    assert "path: ${{ runner.temp }}/macos-cowork-evidence/" in upload


@pytest.mark.parametrize(
    "name", ["cowork-inference-windows", "cowork-inference-macos", "cowork-inference-staging"]
)
def test_cowork_evidence_uploads_only_after_model_names_are_hidden(name):
    job = _cowork_jobs()[name]
    hide = job.split("        id: hide-models\n", 1)[1].split("      - name: ", 1)[0]
    # A tested ref can be a fork's, so it must not supply the script that hides the names.
    assert "run: python .ug-ci-trusted/tests/integration/utils/model_names.py " in hide
    assert re.search(r"(?m)^      - [&*]live-steps-checkout$", job)
    upload = job.split("      - name: Upload Cowork", 1)[1]
    folder = re.search(r'model_names\.py "\$RUNNER_TEMP/([\w-]+)"', hide).group(1)
    assert "continue-on-error: true" in hide
    assert "steps.hide-models.outcome == 'success'" in upload.split("uses:", 1)[0]
    paths = re.findall(r"\$\{\{ runner\.temp \}\}/([\w-]+)/", upload)
    assert paths and set(paths) == {folder}


def test_cowork_trusted_checkout_supplies_the_script_that_hides_model_names():
    checkout = _workflow("cowork.yml").split("- &live-steps-checkout\n", 1)[1]
    checkout = checkout.split("\n      - ", 1)[0]
    assert "ref: ${{ github.sha }}" in checkout
    folders = checkout.split("sparse-checkout: |\n", 1)[1].split("persist-credentials", 1)[0]
    assert folders.split() == [".github/actions", "tests/integration/utils"]


@pytest.mark.parametrize("label", [None, "", " ", 5, ["x"]])
def test_desktop_model_without_a_text_label_fails(tmp_path, label):
    session = SimpleNamespace(
        home=tmp_path,
        env={"XDG_CONFIG_HOME": str(tmp_path), "LOCALAPPDATA": str(tmp_path)},
        record=lambda *_: None,
    )
    profile = desktop_config_library(session) / "5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6.json"
    profile.parent.mkdir(parents=True)
    models = [{"name": "good", "labelOverride": "Good"}, {"name": "bad", "labelOverride": label}]
    profile.write_text(json.dumps({"inferenceModels": models, "inferenceCustomHeaders": {}}))
    with pytest.raises(AssertionError, match="1 of 2 models have no label"):
        assert_desktop_model_labels(session, {"good": "Good"}, provider="main.models.provider")


def test_cowork_tasks_enable_expected_response_model_checks():
    jobs = _cowork_jobs()
    for name in ("cowork-inference-windows", "cowork-inference-macos"):
        assert "UG_COWORK_VERIFY_MODEL: ${{ matrix.source.model }}" in jobs[name]
        routing_name = (
            "Assert Cowork global Smart Routing on"
            if name.endswith("macos")
            else "Assert Cowork Smart Routing on then off"
        )
        routing = jobs[name].split(f"      - name: {routing_name}\n", 1)[1]
        assert "UG_COWORK_VERIFY_MODEL: system.ai.claude-sonnet-4-6" in routing
    assert "UG_COWORK_VERIFY_MODEL: claude-haiku-4-5-20251001" in jobs["cowork-inference-staging"]
    macos = {entry["id"]: entry for entry in _cowork_input_default("macos_sources")}
    # The hosted GPT and OSS sources keep their file-read-only coverage.
    for model in ("system.ai.gpt-6-luna", "system.ai.glm-5-3-flash"):
        entry = next(source for source in macos.values() if source["model"] == model)
        assert entry["checks"] == ["file"]


def test_all_cowork_desktop_lanes_install_update_policy_before_launch():
    root = Path(__file__).parent.parent
    windows = (root / "scripts/cowork-inference/install-desktop.ps1").read_text()
    macos = (root / "scripts/cowork-inference/macos/install-desktop.sh").read_text()
    assert windows.index("update-policy.py") < windows.index("Add-AppxPackage -Path")
    policy_call = windows[windows.index("update-policy.py") :]
    assert policy_call.splitlines()[1].strip().startswith("if ($LASTEXITCODE -ne 0)")
    assert 'GITHUB_ACTIONS="$GITHUB_ACTIONS"' in macos
    cache_end = macos.index("\nfi\n", macos.index("COWORK_VERIFIED_APP_CACHE_HIT"))
    assert cache_end < macos.index("update-policy.py")
    covered = set()
    for name, job in _cowork_jobs().items():
        if "scripts/cowork-inference/test-inference.ps1" in job:
            assert job.index("download-desktop.ps1") < job.index("test-inference.ps1")
            covered.add(name)
        if "scripts/cowork-inference/macos/terminal.py" in job:
            assert job.index("macos/install-desktop.sh") < job.index("macos/terminal.py")
            covered.add(name)
    assert covered == {
        "cowork-inference-windows",
        "cowork-inference-staging",
        "cowork-inference-macos",
    }


def test_unit_timing_audit_detects_materially_stale_weights():
    from scripts.unit_test_times import stale_file_weights

    recorded = {
        "tests/test_stale.py": [0.01, 90],
        "tests/test_normal.py": [5.0, 50],
        "tests/test_small_change.py": [1.0, 20],
    }
    measured = {
        "tests/test_stale.py": [50.39, 135],
        "tests/test_normal.py": [50.0, 50],
        "tests/test_small_change.py": [2.0, 22],
        "tests/test_new.py": [40.0, 40],
        "tests/test_small_new.py": [15.0, 8],
    }
    # A file missing from the weights is stale whatever its size: the planner only estimates it.
    assert stale_file_weights(recorded, measured) == {
        "tests/test_stale.py": (90, 135),
        "tests/test_new.py": (None, 40),
        "tests/test_small_new.py": (None, 8),
    }


def test_unit_test_times_warns_on_materially_stale_weights(tmp_path):
    """Case-count drift only skews shard balancing, so it warns without failing the job."""
    from tests import shard

    files = shard.test_files()
    first = Path(files[0])
    count = (
        max(shard.load_times(system)["files"][files[0]][1] for system in ("Linux", "Windows")) + 11
    )
    cases = [(f"tests.{first.stem}", f"test_{i}", 0.1) for i in range(count)]
    for system in ("Linux", "Windows"):
        _write_unit_shard_artifact(
            tmp_path / "shards", system, first_file_cases=cases, first_file_collected=count
        )
    result, output = _audit_unit_shards(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "::warning::Unit test weights are stale" in result.stdout
    assert f"{files[0]}: recorded" in result.stdout
    assert f"measured {count}" in result.stdout
    assert output.is_file()


# --- Scheduled Flaky Test Runs: the quarantine recovery lane ---------------------------------


def _flaky_jobs():
    return _jobs("scheduled-flaky-tests.yml")


def test_flaky_workflow_runs_every_30_minutes_and_never_on_prs():
    """The recovery lane runs only from the default branch: its unsoftened quarantined
    checks and real pytest outcomes must never gate or execute a PR."""
    source = _workflow("scheduled-flaky-tests.yml")
    header = source.split("\njobs:\n", 1)[0]
    trigger = header.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]
    assert "cron: '*/30 * * * *'" in trigger
    assert "workflow_dispatch:" in trigger
    assert "pull_request" not in trigger and "push:" not in trigger
    # A Cowork leg can outlast the 30-minute cadence; the next run waits rather than
    # cancelling it mid-leg (a cancelled run is no recovery evidence).
    assert "cancel-in-progress: false" in header
    assert "name: Scheduled Flaky Test Runs" in header


def test_flaky_fetch_fails_closed_like_no_other_quarantine_consumer():
    """ci.yml fetches fail open (an unreachable table must never block CI); here the
    opposite holds: `--required` turns a failed fetch into a red run, because an empty
    run must never look like a pass (docs/flaky-test-quarantine.md)."""
    jobs = _flaky_jobs()
    assert "--required" in jobs["quarantine-list"]
    assert "continue-on-error" not in jobs["quarantine-list"]
    # Same Lakebase location and credentials as ci.yml's quarantine-list job.
    ci_job = (
        _workflow("ci.yml").split("\n  quarantine-list:\n", 1)[1].split("\n  unit-linux:", 1)[0]
    )
    for setting in (
        "LAKEBASE_WORKSPACE_HOST:",
        "LAKEBASE_ENDPOINT:",
        "LAKEBASE_PG_HOST:",
        "QUARANTINE_TABLE: quarantined_tests",
        "QUARANTINE_BRANCH: main",
        "secrets.E2E_ADMIN_SP_CLIENT_ID",
        "secrets.E2E_ADMIN_SP_CLIENT_SECRET",
        "secrets.DATABRICKS_BEARER",
    ):
        assert setting in jobs["quarantine-list"], setting
        assert setting in ci_job, setting
    assert "--disabled" not in _workflow("ci.yml")
    # The planner consumes the artifact the fetch produced and every lane keys on its
    # counts, so an empty list skips every lane and the run stays green.
    assert "scripts/flaky_plan.py" in jobs["flaky-plan"]
    assert re.search(r"(?m)^    needs: quarantine-list$", jobs["flaky-plan"])


def test_flaky_plan_exposes_every_output_consumed_by_lanes():
    workflow = _workflow("scheduled-flaky-tests.yml")
    plan = _flaky_jobs()["flaky-plan"]
    consumed = set(re.findall(r"needs\.flaky-plan\.outputs\.([a-z0-9_]+)", workflow))
    assert consumed
    for name in consumed:
        assert f"      {name}: ${{{{ steps.plan.outputs.{name} }}}}" in plan
    assert "      - name: Plan the lanes from the quarantine list\n        id: plan\n" in plan


def test_flaky_unrouted_ids_fail_the_run_without_skipping_the_lanes():
    """A stale row fails its own job, not the plan step every lane needs."""
    job = _flaky_jobs()["flaky-unrouted"]
    assert re.search(r"(?m)^    needs: flaky-plan$", job)
    assert "if: ${{ needs.flaky-plan.outputs.unrouted_count != '0' }}" in job
    assert "UNROUTED: ${{ needs.flaky-plan.outputs.unrouted }}" in job
    assert "exit 1" in job


def test_strict_cowork_legs_fail_closed_without_the_quarantine_list():
    """Strict mode with no list would skip every check and pass the leg."""
    download = _workflow("cowork.yml").split("      - &quarantine-download\n", 1)[1]
    download = download.split("      - ", 1)[0]
    assert "continue-on-error: ${{ inputs.strict != true }}" in download


@pytest.mark.parametrize(
    ("job_name", "output", "axis"),
    [
        ("flaky-unit", "unit", "os"),
        ("flaky-e2e", "e2e", "include"),
        ("flaky-integration", "integration", "include"),
        ("flaky-managed", "managed", "include"),
        ("flaky-codex-desktop", "codex_desktop", "include"),
        ("flaky-cuj", "cuj", "include"),
    ],
)
def test_flaky_matrix_uses_the_planner_array(job_name, output, axis):
    job = _flaky_jobs()[job_name]
    assert (
        f"      matrix:\n        {axis}: ${{{{ fromJSON(needs.flaky-plan.outputs.{output}_matrix) }}}}"
        in job
    )
    assert f"needs.flaky-plan.outputs.{output}_count != '0'" in job


@pytest.mark.parametrize(
    "lane",
    ["flaky-unit", "flaky-e2e", "flaky-claude-mod"],
)
def test_flaky_pytest_lanes_run_only_the_quarantined_cases(lane):
    """Each pytest lane passes the node ids the planner selected and inverts the
    quarantine plugin (UG_QUARANTINE_ONLY), so the quarantined cases run for real and
    everything else is deselected; JUnit uploads keep the flaky-* artifact names."""
    job = _flaky_jobs()[lane]
    assert "UG_QUARANTINE_ONLY=1" in job
    assert "export UG_QUARANTINE_FILE=" in job
    assert re.search(r"(?m)^          name: quarantine-list$", job)
    assert re.search(r"(?m)^          name: flaky-plan$", job)
    assert re.search(r"(?m)^    if: \$\{{ needs\.flaky-plan\.outputs\..+_count != '0' \}}$", job)
    assert re.search(r"(?m)^          name: flaky-", job)
    # The ids come from the planner's files, never from an untrusted matrix value.
    assert re.search(r"mapfile -t ids < \"\$RUNNER_TEMP/flaky-plan/", job)


def test_every_direct_flaky_pytest_job_requires_the_list_and_inversion():
    jobs = _flaky_jobs()
    direct = {
        name: job
        for name, job in jobs.items()
        if name != "flaky-plan"
        and ("scripts/run_integration.py" in job or re.search(r"(?m)^\s+[^#\n]*\bpytest\b", job))
    }
    assert {
        "flaky-unit",
        "flaky-e2e",
        "flaky-claude-mod",
        "flaky-managed",
        "flaky-managed-opencode",
        "flaky-codex-desktop",
        "flaky-headless-windows",
        "flaky-installation",
        "flaky-installation-windows",
        "flaky-cuj",
    } <= direct.keys()
    for name, job in direct.items():
        steps = job.split("\n      - ")
        downloads = [
            step for step in steps if re.search(r"(?m)^          name: quarantine-list$", step)
        ]
        assert len(downloads) == 1, name
        assert "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333" in downloads[0]
        assert "path: ${{ runner.temp }}/quarantine" in downloads[0]
        assert "continue-on-error" not in downloads[0]
        runs = [
            step
            for step in steps
            if "scripts/run_integration.py" in step or re.search(r"(?m)^\s+[^#\n]*\bpytest\b", step)
        ]
        assert runs, name
        for step in runs:
            assert "UG_QUARANTINE_ONLY=1" in step or "UG_QUARANTINE_ONLY: '1'" in step, name


@pytest.mark.parametrize(
    ("job_name", "matrix_input", "axis"),
    [
        ("cowork-inference-windows", "windows_sources", "source"),
        ("cowork-inference-macos", "macos_sources", "source"),
        ("cowork-inference-staging", "staging_checks", "check"),
    ],
)
def test_cowork_workflow_gates_check_steps_by_the_strict_input(job_name, matrix_input, axis):
    """The shared Cowork workflow runs the same steps for both callers; `strict` only
    changes the edges. CI (strict=false) runs every check and softens the quarantined
    ones; the Scheduled Flaky Test Runs workflow (strict=true) never softens a quarantined
    assert and runs only the quarantined checks plus the journeys they depend on
    (docs/flaky-test-quarantine.md)."""
    job = _cowork_jobs()[job_name]
    assert f"inputs.{matrix_input} != '[]'" in job
    assert (
        f"      matrix:\n        {axis}: ${{{{ fromJSON(inputs.{matrix_input}) }}}}\n    env:"
        in job
    )
    for step in job.split("      - name: ")[1:]:
        name = step.split("\n", 1)[0]
        head = step.split("\n      - ", 1)[0]
        # Only the quarantinable assert steps may soften, and only for softened callers.
        softening = re.search(r"(?m)^        continue-on-error: (.+)$", head)
        if softening and softening.group(1) != "true":  # advisory probes stay soft
            assert softening.group(1).startswith(
                "${{ inputs.strict != true && steps.quarantine.outputs."
            ), (job_name, name)
        # The staging legs are one quarantined check each, so both the onboarding
        # step and the check always run; the Windows and macOS legs share one
        # Desktop session and gate each check by its quarantine flag.
        if job_name != "cowork-inference-staging" and (
            name.startswith("Assert") or name.startswith("Configure and assert")
        ):
            condition = re.search(r"(?m)^        if: (.+)$", head)
            assert condition is not None, (job_name, name)
            # Strict gating, and the prerequisite outcome gating stays: a failed
            # journey leaves dependent checks skipped (UNKNOWN), never FAIL.
            assert "inputs.strict != true ||" in condition.group(1), (job_name, name)


def test_cowork_callers_choose_the_mode_and_the_legs():
    integration = _workflow("integration.yml")
    call = _job_of(integration, "cowork")
    # Required CI softens: no strict input, and the full default matrices apply.
    assert "strict" not in call
    assert "windows_sources" not in call
    flaky = _job_of(_workflow("scheduled-flaky-tests.yml"), "flaky-cowork")
    assert "strict: true" in flaky
    for matrix in ("windows_sources", "macos_sources", "staging_checks"):
        assert f"{matrix}: ${{{{ needs.flaky-plan.outputs.cowork_" in flaky
    assert "secrets: inherit" in flaky
    # The macOS-only build job skips when the strict caller passes no macOS legs.
    wheels = _cowork_jobs()["cowork-build-wheels"]
    condition = re.search(r"(?m)^    if: (.+)$", wheels)
    assert condition is not None
    # The build wheels feed the macOS and the (offline-installing) staging legs.
    assert (
        "inputs.strict != true || inputs.macos_sources != '[]' || inputs.staging_checks != '[]'"
        in condition.group(1)
    )
    # The macOS leg cannot read the quarantine flags in step env, so the strict
    # routing bootstrap lands in GITHUB_ENV from the any-of flag.
    macos = _cowork_jobs()["cowork-inference-macos"]
    assert "routing-bootstrap=cowork::macos::${{ matrix.source.id }}::routing-on" in macos
    assert "UG_COWORK_ROUTING_BOOTSTRAP=$bootstrap" in macos


def test_flaky_integration_lanes_run_exact_ids_in_their_lanes_environment():
    """Every integration lane of the flaky workflow runs the quarantined ids the planner
    routed to it, through the shared live-steps action with that lane's own runner,
    versions, workspace and secrets (docs/flaky-test-quarantine.md)."""
    flaky = _workflow("scheduled-flaky-tests.yml")
    job = _job_of(flaky, "flaky-integration")
    assert "runs-on: ${{ fromJSON(matrix.runner) }}" in job
    assert "LIVE_STEPS_USE" in job or "- uses: ./.ug-ci-trusted/.github/actions/live-steps" in job
    # One ids file per (lane, OS) leg: the legs of a lane deselect different ids.
    assert "ids_file: ${{ runner.temp }}/flaky-plan/${{ matrix.ids_file }}" in job
    assert "ARTIFACT_NAME: ${{ matrix.artifact }}" in job
    # The staging MPS legs authenticate against the staging workspace; every other
    # leg uses the CI workspace bearer.
    assert "matrix.workspace == 'staging'" in job
    assert "secrets.UG_ANTHROPIC_MPS_CLIENT_SECRET" in job
    assert (
        "COPILOT_APP_LOGIN: ${{ matrix.lane == 'copilot-app' && secrets.COPILOT_APP_LOGIN || '' }}"
        in job
    )
    assert "DESKTOP_APP: ${{ matrix.desktop_app && 'true' || '' }}" in job
    setup = job.split("      - name: Prepare the GitHub Copilot app\n", 1)[1]
    setup = setup.split("\n      - ", 1)[0]
    assert "if: ${{ matrix.lane == 'copilot-app' }}" in setup
    assert "uses: ./.ug-ci-trusted/.github/actions/setup-copilot-app" in setup
    assert "asset: ${{ matrix.app_asset }}" in setup
    assert "UG_INTEGRATION_COPILOT_APP_VERSION: ${{ steps.app.outputs.version }}" in job
    assert "UG_INTEGRATION_COPILOT_APP_SHA256: ${{ steps.app.outputs.sha256 }}" in job
    # JUnit evidence keeps flaky-* names the automation can parse.
    assert re.search(r"ARTIFACT_NAME: \$\{\{ matrix\.artifact \}\}", job)
    managed = _job_of(flaky, "flaky-managed")
    assert "--tests-file" in managed
    for lane in (
        "flaky-managed-opencode",
        "flaky-codex-desktop",
        "flaky-headless-windows",
        "flaky-installation",
        "flaky-installation-windows",
        "flaky-cuj",
    ):
        section = _job_of(flaky, lane)
        assert "--tests-file" in section or "flaky-plan/" in section, lane
    cuj = _job_of(flaky, "flaky-cuj")
    assert "UG_QUARANTINE_ONLY=1" in cuj
    assert "--confcutdir=tests/e2e_cuj" in cuj


def test_live_steps_runs_exact_ids_when_the_flaky_lanes_pass_them():
    """The shared live action selects with the lane's marker unless a caller passes an
    ids file, in which case exactly those node ids run (docs/flaky-test-quarantine.md)."""
    action = LIVE_STEPS.read_text()
    download = action.split("    - name: Download the quarantine list\n", 1)[1].split("    - ", 1)[
        0
    ]
    assert "continue-on-error: ${{ inputs.ids_file == '' }}" in download
    run = action.split("    - name: Run the selected live cases", 1)[1]
    # run_integration.py takes pytest filters only after `--` (an argparse REMAINDER).
    assert 'selection=(-- -m "$TEST_MARKER")' in run
    # The input reaches the script through env, never template expansion.
    assert "LIVE_IDS_FILE: ${{ inputs.ids_file }}" in run
    assert 'args+=(--tests-file "$LIVE_IDS_FILE")' in run
    assert "selection=()" in run
    # A named but missing ids file fails instead of running the whole marker lane.
    assert "::error::ids_file $LIVE_IDS_FILE does not exist" in run
    assert '"${selection[@]+"${selection[@]}"}"' in run


def test_staging_cowork_build_isolation_uses_transferred_windows_wheels():
    jobs = _cowork_jobs()
    producer = jobs["cowork-build-wheels"]
    staging = jobs["cowork-inference-staging"]
    assert "--platform win_amd64" in producer
    assert "--only-binary=:all:" in producer
    assert "https://pypi-proxy.cloud.databricks.com/simple/" in producer
    assert "needs: [cowork-build-wheels]" in staging
    assert "name: cowork-windows-build-wheels" in producer
    restore = staging.split("      - name: Restore Windows build dependency wheels\n", 1)[1]
    assert "name: cowork-windows-build-wheels" in restore
    assert "path: ${{ runner.temp }}/desktop-ug-runtime/build-wheels" in restore
    assert staging.index("name: Restore Windows build dependency wheels") < staging.index(
        "name: Install Claude Desktop and the checkout"
    )
    installer = (
        Path(__file__).parent.parent / "scripts/cowork-inference/install-dependencies.ps1"
    ).read_text()
    cached = installer.split("$pipArgs = @(if ($CachedDependencies)", 1)[1].split("})", 1)[0]
    assert "'--no-deps', '--no-index', '--find-links'" in cached
    assert "(Join-Path $runtime 'build-wheels')" in cached
    assert "--no-build-isolation" not in installer


def test_release_creates_the_tag_atomically_at_the_tested_commit():
    # `gh release create` silently reuses an existing tag and ignores --target, so
    # a tag pushed mid-CI would release a different commit. The tag must be looked
    # up and created explicitly via the API (which fails on an existing ref) before
    # the release, and gh must be told to verify it instead of creating it. Same-SHA
    # skip paths make re-running failed jobs safe.
    job = _workflow("release.yml").split("\n  github-release:\n", 1)[1]
    lookup = job.index("git/ref/tags/")
    creation = job.index("git/refs")
    release_create = job.index("gh release create")
    assert lookup < creation < release_create
    assert '-f sha="$GITHUB_SHA"' in job
    assert "--verify-tag" in job
    assert "--target" not in job
    assert "skipping creation" in job
    assert "gh release view" in job
    assert "not the tested commit" in job


def test_integration_concurrency_group_separates_reusable_workflow_callers():
    # github.workflow is the caller's workflow name when integration.yml is called
    # as a reusable workflow (ci.yml, fork-integration.yml, release.yml), so called
    # runs get their own group and can't cancel or be cancelled by a direct
    # workflow_dispatch of integration.yml on the same ref.
    concurrency = (
        _workflow("integration.yml").split("\nconcurrency:\n", 1)[1].split("\njobs:\n", 1)[0]
    )
    assert (
        "group: integration-${{ github.event.pull_request.number "
        "|| github.event.issue.number || github.ref }}-${{ github.workflow }}"
        "-${{ github.event_name }}" in concurrency
    )
    assert "cancel-in-progress: ${{ github.event_name != 'schedule' }}" in concurrency


def test_pyproject_renders_prerelease_stages_in_built_versions():
    # A pre-release tag (e.g. v0.2.2rc1) must not build as the final version: the
    # format-jinja template renders the PEP 440 stage + revision in both the
    # tagged (distance 0) and the off-tag local-segment branches.
    pyproject = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text()
    format_jinja = re.search(r'(?m)^format-jinja = "(.*)"$', pyproject).group(1)
    stage_render = "{% if stage in ['a', 'b', 'rc'] %}{{ stage }}{{ revision }}{% endif %}"
    assert format_jinja.count(stage_render) == 2
    assert format_jinja.index(stage_render) < format_jinja.index("+{{ distance }}")


def test_macos_cleanup_bounds_preserve_setup_allowance_and_quarantine_outcomes():
    job = _cowork_jobs()["cowork-inference-macos"]
    ceilings = {
        "Verify and finish the shared Desktop session": 3,
        "Stop desktop processes": 2,
        "Restore Cowork MCP policy": 2,
        "Revoke the Desktop PAT": 2,
        "Hide models that aren't announced in the evidence": 1,
        "Upload Cowork inference evidence": 3,
    }
    for name, ceiling in ceilings.items():
        step = job.split(f"      - name: {name}\n", 1)[1].split("      - name: ", 1)[0]
        assert f"timeout-minutes: {ceiling}\n" in step
        assert re.search(r"if: (\$\{\{ )?always\(\)", step)
    finalizer = job.split("      - name: Verify and finish the shared Desktop session\n", 1)[
        1
    ].split("      - name: ", 1)[0]
    assert "continue-on-error" not in finalizer
    for capability in ("file", "skill", "routing-on", "routing-off", "mcp"):
        assert (
            f"inputs.strict != true && steps.quarantine.outputs.{capability} == 'true' && steps.cowork-{capability}.outcome == 'failure'"
            in finalizer
        )
        assert f"id: cowork-{capability}\n" in job
    assert "steps.cowork-stop.outcome" in job
    previous = {
        "databricks": 340,
        "anthropic-relay": 230,
        "databricks-gpt": 130,
        "databricks-oss": 130,
    }
    for source in _cowork_input_default("macos_sources"):
        assert source["timeout"] >= previous[source["id"]] + sum(ceilings.values())


def test_release_api_jobs_run_on_the_protected_runner_group():
    # The GitHub API is IP-allowlisted for the org, so the validate and
    # github-release jobs must run on the protected runner pool; hosted runners
    # get HTTP 403. The build job only builds and stays on hosted runners.
    release = _workflow("release.yml")
    validate = release.split("\n  validate:\n", 1)[1].split("\n  ci:\n", 1)[0]
    release_job = release.split("\n  github-release:\n", 1)[1]
    for job in (validate, release_job):
        assert "group: databricks-protected-runner-group\n" in job
        assert "labels: linux-ubuntu-latest\n" in job
    build = release.split("\n  build:\n", 1)[1].split("\n  github-release:\n", 1)[0]
    assert "runs-on: ubuntu-latest" in build
    assert "databricks-protected-runner-group" not in build


def test_release_schedule_auto_bumps_the_patch_version():
    # The scheduled weekday run is the only auto-bump path: it bumps the patch of
    # the newest stable tag and skips itself when ANY v* tag (stable or
    # pre-release, annotated included) already points at the dispatched commit.
    # Manual dispatch requires an explicit version. Downstream jobs read the
    # resolved version from validate's outputs and all stay off when skipped.
    release = _workflow("release.yml")
    trigger = release.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert "cron: '0 15 * * 1-5'" in trigger
    assert "required: true" in trigger
    assert "required: false" not in trigger
    validate = release.split("\n  validate:\n", 1)[1].split("\n  ci:\n", 1)[0]
    assert "version: ${{ steps.resolve.outputs.version }}" in validate
    assert "skip: ${{ steps.resolve.outputs.skip }}" in validate
    assert '[ "$EVENT_NAME" != schedule ] && [ -z "$VERSION_INPUT" ]' in validate
    assert "the scheduled run bumps the patch automatically" in validate
    assert "refs/tags/v*) ;; *) continue ;; esac" in validate  # skip scan: any v* tag
    assert "set -euo pipefail" in validate
    rest = release.split("\n  validate:\n", 1)[1]
    for name, version_expected in (("ci:", False), ("build:", True), ("github-release:", True)):
        job = re.split(r"\n  [a-z][a-z0-9-]*:\n", rest.split(f"\n  {name}", 1)[1], maxsplit=1)[0]
        assert "if: needs.validate.outputs.skip != 'true'" in job
        assert ("needs.validate.outputs.version" in job) is version_expected
        assert "inputs.version" not in job
    assert release.count("inputs.version") == 1  # only validate's VERSION_INPUT env
