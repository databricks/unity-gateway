"""Sending the workspace selection to a host that serves several workspaces.

Every request and every agent config bound to such a host carries the selected workspace; nothing
changes for a single-workspace host.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import urllib.error
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qsl, urlsplit

import pytest
from typer.testing import CliRunner

import ucode.databricks as db_mod
import ucode.workspace as workspace_mod
from tests.endpoint_rates_transport import (
    OTHER_WORKSPACE,
    SYNTHETIC_BEARER,
    WORKSPACE,
    EndpointRatesTransport,
)
from ucode import cli, gateway_proxy, mcp, mcp_connection_login, skills_usage
from ucode.agents import claude, codex, copilot, gemini, kilo, opencode, pi, vscode
from ucode.smart_routing import codex_first_prompt_util, codex_routing
from ucode.smart_routing.codex_hooks import _routing_hook_argv
from ucode.state import build_agent_state
from ucode.workspace import (
    activate,
    activate_state,
    pin,
    response_workspace_mismatch,
    signin_redirect_reason,
    workspace_failure_reason,
    workspace_headers,
    workspace_id_args,
)

SHARED = "https://acme.cloud.databricks.com"
CLASSIC = "https://dbc-1.cloud.databricks.com"
WSID = "111"
SELECTOR = {"X-Databricks-Org-Id": WSID, "X-Databricks-Workspace-Id": WSID}


@pytest.fixture
def selected():
    activate(SHARED, WSID)
    yield
    activate(None, None)


class TestWorkspaceHeaders:
    def test_nothing_without_a_selection(self):
        assert workspace_headers(f"{SHARED}/api") == {}

    def test_classic_state_selects_nothing(self):
        activate_state({"workspace": CLASSIC})
        assert workspace_headers(f"{CLASSIC}/api") == {}
        assert workspace_id_args(CLASSIC) == []

    def test_only_for_the_selected_host(self, selected):
        assert workspace_headers(f"{SHARED}/ai-gateway/anthropic/v1/messages") == SELECTOR
        assert workspace_headers(SHARED) == SELECTOR
        assert workspace_headers(f"{CLASSIC}/api") == {}
        assert workspace_headers("https://app-1.aws.databricksapps.com/mcp") == {}
        assert workspace_headers() == SELECTOR

    def test_helper_args(self, selected):
        assert workspace_id_args(SHARED) == ["--workspace-id", WSID]
        assert workspace_id_args(CLASSIC) == []

    def test_stable_connection_id_sends_workspace_id_only(self):
        connection_id = "1b4e28ba-2fa1-11d2-883f-0016d3cca427"
        activate(SHARED, connection_id)
        try:
            assert workspace_headers(SHARED) == {"X-Databricks-Workspace-Id": connection_id}
            assert workspace_id_args(SHARED) == ["--workspace-id", connection_id]
            assert response_workspace_mismatch(f"{SHARED}/api", "222") is None
        finally:
            activate(None, None)

    def test_pinned_selection_survives_loading_state(self):
        pin(SHARED, WSID)
        activate_state({"workspace": SHARED, "workspace_id": "222"})
        assert workspace_headers(SHARED)["X-Databricks-Org-Id"] == WSID


class TestActivation:
    def test_configure_selects_the_new_workspace_after_loading_the_previous_one(self, monkeypatch):
        import ucode.cli as cli_mod

        previous = {"workspace": SHARED, "workspace_id": "222"}

        def load_previous():
            activate_state(previous)
            return dict(previous)

        monkeypatch.setattr(cli_mod, "load_state", load_previous)
        monkeypatch.setattr(cli_mod, "save_state", lambda state: None)
        monkeypatch.setattr(cli_mod, "build_shared_base_urls", lambda workspace: {})
        monkeypatch.setattr(cli_mod, "purge_cross_workspace_mcp_residue", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "_find_profile_name", lambda workspace, workspace_id: "p")
        cli_mod.configure_shared_state(f"{SHARED}?w={WSID}", skip_preflight=True)
        assert workspace_headers(SHARED) == SELECTOR

    def test_saving_state_without_its_workspace_keeps_the_selection(self, tmp_path):
        from ucode.state import save_state

        save_state({"workspace": SHARED, "workspace_id": WSID})
        save_state({"profile": "p"})
        assert workspace_headers(SHARED) == SELECTOR


class TestFailureReasons:
    def test_no_selection_on_a_multi_workspace_host(self):
        with patch.object(workspace_mod, "host_type", return_value="unified"):
            reason = signin_redirect_reason(f"{SHARED}/api/2.0/x")
        assert "serves several workspaces" in reason
        assert f"{SHARED}?w=<workspace id>" in reason

    def test_unknown_selected_workspace(self, selected):
        assert "workspace 111" in signin_redirect_reason(f"{SHARED}/api/2.0/x")

    def test_single_workspace_host(self):
        with patch.object(workspace_mod, "host_type", return_value="workspace"):
            reason = signin_redirect_reason(f"{CLASSIC}/api/2.0/x")
        assert "token was rejected" in reason
        assert f"databricks auth login --host {CLASSIC}" in reason

    def test_rejected_token_for_the_selected_workspace_keeps_the_sign_in_steps(self, selected):
        reason = workspace_failure_reason(f"{SHARED}/api", 400, "Invalid Token")
        assert reason is not None and "another account" in reason
        assert f"databricks auth login --host '{SHARED}?w={WSID}'" in reason

    def test_account_admin_403_on_a_multi_workspace_host(self):
        with patch.object(workspace_mod, "host_type", return_value="unified"):
            reason = workspace_failure_reason(
                f"{SHARED}/api/2.0/x", 403, "disabled for users without account admin status"
            )
        assert reason is not None and "serves several workspaces" in reason

    def test_other_failures_are_left_alone(self):
        assert workspace_failure_reason(f"{CLASSIC}/api", 403, "PERMISSION_DENIED") is None

    def test_answer_from_another_workspace(self, selected):
        assert response_workspace_mismatch(f"{SHARED}/api", WSID) is None
        assert response_workspace_mismatch(f"{SHARED}/api", None) is None
        assert "222" in (response_workspace_mismatch(f"{SHARED}/api", "222") or "")


class _Response(io.BytesIO):
    def __init__(self, body: bytes, final_url: str, org_id: str | None = None):
        super().__init__(body)
        self._final_url = final_url
        self.status = 200
        self.headers = Message()
        if org_id:
            self.headers["X-Databricks-Org-Id"] = org_id

    def geturl(self):
        return self._final_url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


class TestHttpChokepoints:
    def _get(self, url, response):
        sent = []

        def urlopen(request, timeout):
            sent.append(request)
            return response

        with patch.object(db_mod, "_http_open", side_effect=urlopen):
            result = db_mod._http_get_json(url, "tok")
        return result, sent[0]

    def test_selected_host_gets_the_headers(self, selected):
        url = f"{SHARED}/api/2.0/x"
        (payload, reason), request = self._get(url, _Response(b"{}", url, WSID))
        assert (payload, reason) == ({}, None)
        assert request.get_header("X-databricks-org-id") == WSID
        assert request.get_header("X-databricks-workspace-id") == WSID

    def test_usage_dashboard_uses_selected_workspace(self, selected):
        url = f"{SHARED}/api/ai-gateway/v2/usage-analytics-dashboard"
        dashboard_url = f"{SHARED}/dashboardsv3/dashboard/published?o={WSID}"
        body = json.dumps({"dashboard_url": dashboard_url}).encode()
        with patch.object(db_mod, "_http_open", return_value=_Response(body, url, WSID)) as urlopen:
            assert db_mod.get_usage_dashboard_url(SHARED, "tok") == dashboard_url

        request = urlopen.call_args.args[0]
        assert request.full_url == url
        assert request.get_header("X-databricks-org-id") == WSID
        assert request.get_header("X-databricks-workspace-id") == WSID

    def test_classic_requests_are_unchanged(self):
        url = f"{CLASSIC}/api/2.0/x"
        _, request = self._get(url, _Response(b"{}", url))
        assert request.get_header("X-databricks-org-id") is None

    def test_sign_in_page_is_reported(self):
        url = f"{SHARED}/api/2.0/x"
        with patch.object(workspace_mod, "host_type", return_value="unified"):
            (payload, reason), _ = self._get(url, _Response(b"<html>", f"{SHARED}/login?next=x"))
        assert payload is None
        assert "serves several workspaces" in (reason or "")

    def test_answer_for_another_workspace_fails(self, selected):
        url = f"{SHARED}/api/2.0/x"
        (payload, reason), _ = self._get(url, _Response(b"{}", url, "222"))
        assert payload is None and "222" in (reason or "")

    def test_probe_reports_the_selection_problem(self):
        reason = workspace_mod.WorkspaceSelectionReason("acme serves several workspaces")
        with (
            patch.object(
                db_mod, "_probe_model_services", return_value=db_mod.GatewayProbe(False, reason)
            ),
            pytest.raises(RuntimeError, match="^acme serves several workspaces$"),
        ):
            db_mod.probe_unity_gateway_capabilities(SHARED, "tok")


class TestHelperArgv:
    def test_bookmark_sdk_requests_keep_the_workspace_selector(self):
        from databricks.sdk.core import ApiClient
        from databricks.sdk.mixins.workspace import WorkspaceExt
        from databricks.sdk.service.iam import CurrentUserAPI
        from databricks.sdk.service.workspace import ImportFormat

        api = object.__new__(ApiClient)
        api._cfg = SimpleNamespace(host=SHARED, workspace_id=WSID, _custom_headers=dict(SELECTOR))
        api._api_client = Mock()
        api._api_client.do.return_value = {}
        CurrentUserAPI(api).me()
        workspace = WorkspaceExt(api)
        workspace.mkdirs("/Users/example/.ug-cloud")
        workspace.upload("/Users/example/.ug-cloud/session.json", b"{}", format=ImportFormat.RAW)
        assert len(api._api_client.do.call_args_list) == 3
        for call in api._api_client.do.call_args_list:
            assert {key: call.kwargs["headers"].get(key) for key in SELECTOR} == SELECTOR

    @pytest.mark.parametrize("harness", ["claude", "codex"])
    def test_demo_preflight_probe_carries_selected_workspace(self, monkeypatch, harness):
        from ucode.smart_routing.demo.preflight import WorkspaceGateway

        monkeypatch.setattr(workspace_mod, "_pinned", False)
        monkeypatch.setattr(
            db_mod, "fetch_databricks_token_without_reauth", lambda *args: "synthetic"
        )
        requests = []

        def open_request(request, **kwargs):
            requests.append(request)
            return _Response(
                b'{"usage":{"input_tokens":1,"output_tokens":1}}', request.full_url, WSID
            )

        monkeypatch.setattr(db_mod, "_http_open", open_request)
        client = WorkspaceGateway({"workspace": SHARED, "workspace_id": WSID})
        try:
            assert client.probe(harness, "system.ai.example") is None
            assert len(requests) == 1
            sent = {key.lower(): value for key, value in requests[0].header_items()}
            assert sent["x-databricks-org-id"] == WSID
            assert sent["x-databricks-workspace-id"] == WSID
            assert sent["authorization"] == "Bearer synthetic"
        finally:
            activate(None, None)

    def test_managed_claude_helper_pins_stdin_workspace_selection(self, monkeypatch, tmp_path):
        from ucode import managed_claude_relay

        monkeypatch.setattr(workspace_mod, "_pinned", False)
        captured = []

        def start(workspace, token, port, **kwargs):
            captured.append((workspace, workspace_headers(workspace), token(False)))
            raise OSError("occupied")

        monkeypatch.setattr(gateway_proxy, "start_relay_proxy", start)
        monkeypatch.setattr(db_mod, "get_databricks_token", lambda *args, **kwargs: "synthetic")
        try:
            managed_claude_relay._serve(
                {
                    "identity": {"workspace": SHARED, "workspace_id": WSID, "profile": "p"},
                    "key": "synthetic-key",
                    "port": 24863,
                    "directory": str(tmp_path),
                }
            )
            assert captured == [(SHARED, SELECTOR, "synthetic")]
        finally:
            activate(None, None)

    def test_cowork_router_hook(self, selected):
        from ucode.agents.desktop.cowork_routing import hook_argv

        argv = hook_argv(SHARED)
        assert argv[argv.index("--host") + 1] == SHARED
        assert argv[argv.index("--workspace-id") + 1] == WSID

    def test_cowork_usage_helper_pins_cold_rate_requests(self, selected, monkeypatch, tmp_path):
        from ucode import config_io
        from ucode.agents.desktop import cowork_routing

        config = {
            "version": 1,
            "workspace": SHARED,
            "workspace_id": WSID,
            "profile": "p",
            "use_pat": False,
        }
        from ucode.agents.desktop import claude as desktop

        directory = tmp_path / "desktop/configLibrary"
        directory.mkdir(parents=True)
        monkeypatch.setattr(desktop, "claude_desktop_directory", lambda: directory)
        desktop.configure_claude_desktop(
            model_ids=["system.ai.claude-sonnet-4-6"],
            base_url=SHARED + "/ai-gateway/anthropic",
            helper_command=sys.executable,
            helper_args=["headers"],
            custom_headers=SELECTOR,
        )
        cowork_routing.write_plugin(tmp_path, config, None)
        native = json.loads((tmp_path / "hooks/cowork-display.json").read_text())
        argv = native["usageCommand"]
        assert argv[argv.index("--workspace-id") + 1] == WSID
        captured = []
        model = "system.ai.claude-sonnet-4-6"
        costs = [
            {
                "unit": "USD",
                "token_costs": [
                    {"token_type": "TOKEN_TYPE_INPUT", "cost": 3},
                    {"token_type": "TOKEN_TYPE_OUTPUT", "cost": 15},
                ],
            }
        ]

        def fetch(request, timeout):
            captured.append((request, timeout))
            payload = {"endpoint_rates": [{"model_source": model, "costs": costs}]}
            return _Response(json.dumps(payload).encode(), request.full_url, WSID)

        monkeypatch.setattr(config_io, "APP_DIR", tmp_path / "state")
        monkeypatch.setattr(workspace_mod, "_pinned", False)
        monkeypatch.setattr(cowork_routing, "get_databricks_token", lambda *args: "synthetic")
        monkeypatch.setattr(db_mod, "_http_open", fetch)
        config_path = tmp_path / "cowork-routing.json"
        snapshot = {
            "version": 2,
            "session_id": "session",
            "entries": [
                {
                    "agent": "main",
                    "served": model,
                    "baseline": model,
                    "usage": {"input_tokens": 100},
                }
            ],
            "pending_steps": 0,
        }
        activate(SHARED, "222")
        try:
            result = CliRunner().invoke(
                cli.app,
                [*argv[3:], "--config", str(config_path), "--session", "session"],
                input=json.dumps(snapshot),
            )
            assert result.exit_code == 0, result.output
            assert "Actual estimated cost" in result.output
            assert len(captured) == 1
            request, timeout = captured[0]
            assert request.get_header("X-databricks-org-id") == WSID
            assert request.get_header("X-databricks-workspace-id") == WSID
            assert 0 < timeout <= cowork_routing.USAGE_REFRESH_TIMEOUT_SECONDS
        finally:
            activate(None, None)

    def test_model_service_metadata_lookup(self, selected):
        url = f"{SHARED}/api/2.1/unity-catalog/model-services/main.team.opaque"
        with patch.object(
            db_mod, "_http_open", return_value=_Response(b"{}", url, WSID)
        ) as urlopen:
            assert db_mod.get_model_service("main.team.opaque", SHARED, "tok") == ({}, None)

        request = urlopen.call_args.args[0]
        assert request.full_url == url
        assert request.get_header("X-databricks-org-id") == WSID
        assert request.get_header("X-databricks-workspace-id") == WSID

    def test_mcp_proxy(self, selected):
        argv = db_mod.build_mcp_proxy_argv(f"{SHARED}/api/2.0/mcp/x", SHARED, "p")
        assert argv[argv.index("--workspace-id") + 1] == WSID

    def test_genie_mcp_proxy_preserves_workspace(self, selected):
        from ucode.mcp import _managed_mcp_entry

        entry = _managed_mcp_entry(
            "genie",
            f"{SHARED}/api/2.0/mcp/x",
            SHARED,
            "p",
            use_pat=False,
            always_load=False,
            http_client=None,
        )
        argv = [entry["command"], *entry["args"]]
        assert argv[argv.index("--workspace-id") + 1] == WSID

    def test_otel_headers(self, selected):
        argv = db_mod.build_otel_headers_argv(SHARED, "p")
        assert argv[argv.index("--workspace-id") + 1] == WSID

    def test_codex_app_background_service_listener(self, selected):
        from ucode.state import save_state

        listener = codex._relay_listener(
            SHARED, codex._selected_workspace_id(SHARED), model_service=True
        )
        assert listener.args["workspace_id"] == WSID
        save_state({"workspace": SHARED, "workspace_id": WSID, "profile": "p"})
        activate(None, None)
        # The background service's entry point pins the workspace its listener was registered for.
        assert codex._saved_service_state(SHARED, listener.args["workspace_id"])["profile"] == "p"
        assert workspace_headers(SHARED) == SELECTOR
        assert codex._selected_workspace_id(CLASSIC) is None

    def test_copilot_seat_runtime(self, selected):
        from ucode.agents import vscode

        argv = vscode.seat_relay_command({"workspace": SHARED, "profile": "p"}, "svc")
        assert argv[argv.index("--workspace-id") + 1] == WSID

    def test_copilot_seat_relay(self, selected):
        from ucode import copilot_seat_relay

        config = copilot_seat_relay.new_config(
            SHARED, "p", "svc", state={"workspace_id": WSID, "profile": "p"}
        )
        assert config.listener().args["state"]["workspace_id"] == WSID

    def test_claude_router_hook_preserves_selection_and_launch_provider(self, selected):
        from ucode.smart_routing.claude_hooks import (
            ROUTE_SUBAGENT_MOD_EVENT,
            ROUTE_VALIDATION_MOD_EVENT,
            routing_hook_argv,
        )

        state = {
            "workspace": SHARED,
            "provider_services": {"claude": "old.schema.provider"},
            "_claude_launch_provider": "new.schema.provider",
            "claude_models": {"0": "system.ai.claude-opus-4-8"},
        }
        for event in (ROUTE_SUBAGENT_MOD_EVENT, ROUTE_VALIDATION_MOD_EVENT):
            argv = routing_hook_argv(state, event)
            assert argv[argv.index("--workspace-id") + 1] == WSID
            assert argv[argv.index("--provider") + 1] == "new.schema.provider"
            assert argv[argv.index("--model") + 1] == "system.ai.claude-opus-4-8"
        assert "--provider" not in routing_hook_argv(state, "session-start")
        del state["_claude_launch_provider"]
        assert "--provider" not in routing_hook_argv(state, ROUTE_SUBAGENT_MOD_EVENT)

    def test_codex_router_hook_preserves_selection_and_launch_provider(self, selected):
        state = {"workspace": SHARED, "_codex_launch_provider": "new.schema.provider"}
        argv = _routing_hook_argv(state, "route-subagent")
        assert argv[argv.index("--workspace-id") + 1] == WSID
        assert argv[argv.index("--provider") + 1] == "new.schema.provider"
        assert "--provider" not in _routing_hook_argv(state, "session-start")
        del state["_codex_launch_provider"]
        assert "--provider" not in _routing_hook_argv(state, "route-subagent")

    def test_orchestrator_prompt_route_hook_preserves_selection(self, selected):
        from shlex import split as shlex_split

        from ucode.smart_routing.orchestrator import _prompt_route_hook

        hook = _prompt_route_hook(
            ["python", "-m", "ucode.smart_routing.orchestrator", "--agent", "codex"],
            {"host": SHARED, "models": ["system.ai.glm-5-3-flash"]},
            agent="codex",
        )
        argv = shlex_split(hook["command"])
        assert argv[argv.index("--host") + 1] == SHARED
        assert argv[argv.index("--workspace-id") + 1] == WSID

    def test_orchestrator_main_pins_the_workspace_before_routing(self, monkeypatch, capsys):
        """``orchestrator.main`` activates the launch's workspace before the hook runs."""
        import io as io_module
        import sys as sys_module

        from ucode.smart_routing import orchestrator

        order: list[str] = []
        monkeypatch.setattr(
            orchestrator, "pin", lambda host, workspace_id: order.append((host, workspace_id))
        )
        monkeypatch.setattr(
            orchestrator,
            "hook_output",
            lambda *args, **kwargs: order.append("hook") or None,
        )
        monkeypatch.setattr(sys_module, "stdin", io_module.StringIO("{}"))
        monkeypatch.setattr(
            sys_module,
            "argv",
            [
                "orchestrator",
                "--agent",
                "codex",
                "--host",
                SHARED,
                "--workspace-id",
                WSID,
            ],
        )
        orchestrator.main()
        assert order == [(SHARED, WSID), "hook"]
        assert capsys.readouterr().out == ""

    def test_refresh_token_child_argv_preserves_selection(self, selected):
        from ucode.smart_routing.prompt_route import _refresh_token_child_argv

        argv = _refresh_token_child_argv(SHARED, "pro", force_refresh=True)
        assert argv[argv.index("--host") + 1] == SHARED
        assert argv[argv.index("--workspace-id") + 1] == WSID
        assert argv[argv.index("--profile") + 1] == "pro"
        assert "--force-refresh" in argv

    def test_refresh_token_child_reads_the_selected_workspace_state(self, monkeypatch, capsys):
        """The refresh child finds the launch's workspace state on a multi-workspace host."""
        from ucode.smart_routing import prompt_route
        from ucode.workspace_key import workspace_key

        seen: dict = {}

        def refresh(state, _workspace, **_kwargs):
            seen.update(state)
            return "minted"

        monkeypatch.setattr(prompt_route.custom_oauth, "launch_token", refresh)
        monkeypatch.setattr(
            prompt_route,
            "load_full_state",
            lambda: {
                "workspaces": {
                    workspace_key(SHARED, WSID): {
                        "custom_oauth": {"client_id": "the-launch-client"}
                    },
                }
            },
        )
        monkeypatch.setattr(
            sys,
            "argv",
            ["prompt_route", "--refresh-token", "--host", SHARED, "--workspace-id", WSID],
        )
        prompt_route.main()
        assert json.loads(capsys.readouterr().out) == {"token": "minted"}
        # The keyed entry — not some other workspace's or the host default — minted it.
        assert seen["custom_oauth"]["client_id"] == "the-launch-client"

    def test_refresh_token_child_pins_the_launch_workspace(self, monkeypatch, capsys):
        """The refresh child re-activates the launch's workspace before refreshing."""
        from ucode.smart_routing import prompt_route

        def refresh(_state, _workspace, **_kwargs):
            # The selection must already be active when the refresh starts.
            assert workspace_mod.workspace_headers(SHARED) == SELECTOR
            return "minted"

        monkeypatch.setattr(prompt_route.custom_oauth, "launch_token", refresh)
        monkeypatch.setattr(prompt_route, "load_full_state", lambda: {"workspaces": {}})
        monkeypatch.setattr(
            sys,
            "argv",
            ["prompt_route", "--refresh-token", "--host", SHARED, "--workspace-id", WSID],
        )
        # The autouse _reset_selected_workspace fixture restores the selection and
        # _pinned through monkeypatch, so no manual undo is needed here.
        prompt_route.main()
        assert json.loads(capsys.readouterr().out) == {"token": "minted"}

    def test_codex_first_prompt_route_command(self, selected, tmp_path, monkeypatch):
        routing_file = tmp_path / "routing.json"
        monkeypatch.setenv(codex_first_prompt_util.ROUTING_FILE_ENV_VAR, str(routing_file))
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")
        codex_first_prompt_util.write_routing_file({"workspace": SHARED}, ["system.ai.gpt-5-6-sol"])
        argv = json.loads(routing_file.read_text())["command"]
        assert argv[argv.index("--workspace-id") + 1] == WSID

        # The client runs the command in a fresh process, which only its pin selects.
        activate(None, None)
        selections = []

        def urlopen(request, timeout):
            selections.append(request.get_header("X-databricks-workspace-id"))
            raise urllib.error.URLError("stop")

        monkeypatch.setattr(cli, "_router_hook_token", lambda *_args: "tok")
        monkeypatch.setattr(codex_routing.urllib.request, "urlopen", urlopen)
        args = argv[argv.index(codex_first_prompt_util.ROUTE_COMMAND) :]
        result = CliRunner().invoke(cli.app, args, input="Fix the flaky test")

        assert result.exit_code == 0, result.output
        assert selections and set(selections) == {WSID}

    def test_cowork_hook(self, selected):
        from ucode.agents.desktop import cowork

        config = {
            "mcpServers": {
                "gh": {"command": "/bin/ug", "args": ["mcp-proxy", "--url", f"{SHARED}/mcp/gh"]}
            }
        }
        hooks = cowork._connector_hooks(config, SHARED, "p", use_pat=False)
        assert hooks is not None
        command = hooks["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        assert f"--workspace-id {WSID}" in command

    def test_cowork_probe_sends_the_selection(self, selected, monkeypatch):
        import anyio

        from ucode.agents.desktop import cowork_hooks

        seen: dict[str, str] = {}

        class Client:
            def __init__(self, headers, timeout):
                seen.update(headers)
                raise RuntimeError("stop")

        monkeypatch.setattr(cowork_hooks, "_httpx", lambda: type("M", (), {"AsyncClient": Client}))
        with pytest.raises(RuntimeError, match="stop"):
            anyio.run(cowork_hooks._probe, f"{SHARED}/mcp/gh", "tok", 1.0)
        assert seen["X-Databricks-Workspace-Id"] == WSID

    def test_classic_argv_is_unchanged(self):
        assert "--workspace-id" not in db_mod.build_mcp_proxy_argv(f"{CLASSIC}/x", CLASSIC)
        assert "--workspace-id" not in db_mod.build_otel_headers_argv(CLASSIC)


class TestEndpointRatesTransport:
    def fetch(self, transport, home, models, workspace=WORKSPACE, selected=WORKSPACE):
        result = subprocess.run(
            [
                sys.executable,
                "-P",
                "-c",
                "import json, sys; from ucode.databricks import fetch_endpoint_rates; "
                "from ucode.workspace import pin; data = json.load(sys.stdin); "
                "pin(data['selected'], data['workspace_id']); "
                "print(json.dumps(fetch_endpoint_rates(data['workspace'], data['token'], data['models'])))",
            ],
            input=json.dumps(
                {
                    "selected": selected,
                    "workspace_id": WSID,
                    "workspace": workspace,
                    "token": SYNTHETIC_BEARER,
                    "models": models,
                }
            ),
            capture_output=True,
            text=True,
            timeout=40,
            env=transport.child_environment(home),
            cwd=home,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    @pytest.mark.parametrize(
        "workspace,selected,selectors",
        [
            (WORKSPACE + ":8443", WORKSPACE, {}),
            (WORKSPACE + ":8443?w=111", WORKSPACE + ":8443", SELECTOR),
            (WORKSPACE + "?w=111", WORKSPACE, SELECTOR),
            (OTHER_WORKSPACE, WORKSPACE, {}),
        ],
    )
    def test_repeated_names_and_host_scoped_workspace_headers(
        self, tmp_path, workspace, selected, selectors
    ):
        names = ["system.ai.claude-haiku-4-5", "system.ai.claude-sonnet-4-6"]
        rates = [{"model_service": names[0]}]
        with EndpointRatesTransport(tmp_path / "tls", {"model_service_rates": rates}) as transport:
            assert self.fetch(
                transport,
                tmp_path / "home",
                [names[1], "custom.model", names[0], names[1]],
                workspace,
                selected,
            ) == [rates, None]
        # Both the query POST and the fallback GET open their own tunnel to the workspace host.
        assert (
            transport.targets
            == [f"{urlsplit(workspace).hostname}:{urlsplit(workspace).port or 443}"] * 2
        )
        # The query POST answers 404 by default (its flag is off), so both endpoints are used.
        assert len(transport.post_requests) == 1
        post = transport.post_requests[0]
        assert post["path"] == "/api/ai-gateway/v2/endpoint-rates:queryEndpointRates"
        assert post["body"] == {"model_sources": sorted({*names, "custom.model"})}
        assert post["headers"]["authorization"] == f"Bearer {SYNTHETIC_BEARER}"
        assert {name: post["headers"].get(name.lower()) for name in SELECTOR} == {
            name: selectors.get(name) for name in SELECTOR
        }
        # The fallback GET drops the custom name and keeps only the hosted ones.
        assert len(transport.requests) == 1
        request = transport.requests[0]
        url = urlsplit(request["path"])
        assert url.path == "/api/ai-gateway/v2/endpoint-rates:batchGet"
        assert parse_qsl(url.query) == [
            ("databricks_hosted_model_services", name) for name in names
        ]
        assert request["headers"]["authorization"] == f"Bearer {SYNTHETIC_BEARER}"
        assert {name: request["headers"].get(name.lower()) for name in SELECTOR} == {
            name: selectors.get(name) for name in SELECTOR
        }

    def test_query_endpoint_prices_and_normalizes_all_sources(self, tmp_path):
        names = [
            "system.ai.claude-haiku-4-5",
            "custom.catalog.schemas.svc",
            "catalog.schemas.mps.model",
        ]
        entries = [
            {
                "model_source": name,
                "costs": [
                    {
                        "unit": "USD",
                        "token_costs": [{"token_type": "TOKEN_TYPE_INPUT", "cost": 4.0}],
                    }
                ],
            }
            for name in names
        ]
        with EndpointRatesTransport(
            tmp_path / "tls", {}, post_payload={"endpoint_rates": entries}, post_status=200
        ) as transport:
            assert self.fetch(
                transport, tmp_path / "home", [names[2], names[0], names[1], names[0]]
            ) == [
                [{**entry, "model_service": entry["model_source"]} for entry in entries],
                None,
            ]
        assert transport.requests == []
        assert len(transport.post_requests) == 1
        assert transport.post_requests[0]["body"] == {"model_sources": sorted(set(names))}

    def test_query_endpoint_chunks_more_than_200_sources(self, monkeypatch):
        calls = []

        def post(url, token, payload, **_kwargs):
            assert url == f"{WORKSPACE}/api/ai-gateway/v2/endpoint-rates:queryEndpointRates"
            calls.append(payload["model_sources"])
            return {"endpoint_rates": []}, None

        monkeypatch.setattr(db_mod, "_http_post_json", post)
        names = sorted(f"system.ai.model-{index}" for index in range(201))
        assert db_mod.fetch_endpoint_rates(WORKSPACE, SYNTHETIC_BEARER, names) == ([], None)
        assert calls == [names[:200], names[200:]]

    def test_query_chunks_share_one_deadline(self, monkeypatch):
        clock = [0.0]
        monkeypatch.setattr(db_mod.time, "monotonic", lambda: clock[0])
        timeouts = []

        def post(_url, _token, _payload, *, timeout, **_kwargs):
            timeouts.append(timeout)
            clock[0] += 25
            return {"endpoint_rates": []}, None

        monkeypatch.setattr(db_mod, "_http_post_json", post)
        names = sorted(f"system.ai.model-{index}" for index in range(401))
        assert db_mod.fetch_endpoint_rates(WORKSPACE, SYNTHETIC_BEARER, names, timeout=30) == (
            [],
            "endpoint rates lookup timed out",
        )
        # Chunk 1 gets the whole budget, chunk 2 only what it left, and chunk 3 is
        # never sent once the budget is used up.
        assert timeouts == [30.0, 5.0]

    def test_endpoint_rates_preserve_http_origin(self, monkeypatch):
        seen = []

        def get(url, token, *, timeout, headers=None):
            seen.append(url)
            return {"model_service_rates": []}, None

        def post(url, token, payload, **_kwargs):
            seen.append(url)
            # The query endpoint answers 404 while its flag is off.
            return None, "HTTP 404 Not Found: ENDPOINT_NOT_FOUND"

        monkeypatch.setattr(db_mod, "_http_get_json", get)
        monkeypatch.setattr(db_mod, "_http_post_json", post)
        assert db_mod.fetch_endpoint_rates(
            "http://rates.test:8080?w=111", SYNTHETIC_BEARER, ["system.ai.claude-haiku-4-5"]
        ) == ([], None)
        assert (
            seen[0] == "http://rates.test:8080/api/ai-gateway/v2/endpoint-rates:queryEndpointRates"
        )
        assert seen[1].startswith(
            "http://rates.test:8080/api/ai-gateway/v2/endpoint-rates:batchGet?"
        )

    def test_custom_names_make_no_get_request_while_the_flag_is_off(self, tmp_path):
        # Names outside system.ai reach only the query endpoint; batchGet cannot price
        # them, so its fallback is an empty answer rather than a failure.
        with EndpointRatesTransport(tmp_path / "tls", {}) as transport:
            assert self.fetch(
                transport, tmp_path / "home", ["custom.model", "claude-sonnet-4-6"]
            ) == [[], None]
            assert self.fetch(transport, tmp_path / "home", []) == [
                [],
                "no model services to price",
            ]
        assert transport.requests == []
        assert len(transport.post_requests) == 1

    @pytest.mark.parametrize(
        "payload,expected",
        [
            ([], [[], "endpoint-rates returned an unexpected response shape"]),
            ({}, [[], None]),
            ({"model_service_rates": []}, [[], None]),
            (
                {"model_service_rates": {}},
                [[], "endpoint-rates returned an unexpected response shape"],
            ),
            (
                {"model_service_rates": None},
                [[], "endpoint-rates returned an unexpected response shape"],
            ),
            (
                {"model_service_rates": "invalid"},
                [[], "endpoint-rates returned an unexpected response shape"],
            ),
            (
                {
                    "model_service_rates": [
                        None,
                        "invalid",
                        [],
                        {"model_service": "system.ai.example"},
                    ]
                },
                [[], "endpoint-rates returned an unexpected response shape"],
            ),
            *[
                (
                    {"model_service_rates": [entry]},
                    [[], "endpoint-rates returned an unexpected response shape"],
                )
                for entry in [
                    "x",
                    {},
                    {"model_service": None},
                    {"model_service": ""},
                    {"model_service": " "},
                ]
            ],
        ],
    )
    def test_response_shapes(self, monkeypatch, query_rates_flag_off, payload, expected):
        # The TLS cases above cover transport; this matrix exercises the real response parser.
        # The query endpoint answers 404 so the batchGet parser is under test.
        monkeypatch.setattr(db_mod, "_http_get_json", lambda *_args, **_kwargs: (payload, None))
        assert (
            list(db_mod.fetch_endpoint_rates(WORKSPACE, SYNTHETIC_BEARER, ["system.ai.example"]))
            == expected
        )

    @pytest.mark.parametrize(
        "payload,expected",
        [
            ([], [[], "endpoint-rates returned an unexpected response shape"]),
            ({}, [[], None]),
            ({"endpoint_rates": []}, [[], None]),
            ({"endpoint_rates": {}}, [[], "endpoint-rates returned an unexpected response shape"]),
            (
                {"endpoint_rates": None},
                [[], "endpoint-rates returned an unexpected response shape"],
            ),
            (
                {"endpoint_rates": "invalid"},
                [[], "endpoint-rates returned an unexpected response shape"],
            ),
            # The GET matrix covers the per-entry shapes; both paths share one validator.
            (
                {"endpoint_rates": [{"model_source": "custom.example"}]},
                [[{"model_source": "custom.example", "model_service": "custom.example"}], None],
            ),
        ],
    )
    def test_query_response_shapes(self, monkeypatch, payload, expected):
        monkeypatch.setattr(db_mod, "_http_post_json", lambda *_args, **_kwargs: (payload, None))
        assert (
            list(db_mod.fetch_endpoint_rates(WORKSPACE, SYNTHETIC_BEARER, ["system.ai.example"]))
            == expected
        )

    @pytest.mark.parametrize("disconnect", [False, True])
    def test_http_and_connection_failures_are_optional(self, tmp_path, disconnect):
        with EndpointRatesTransport(
            tmp_path / "tls", {}, status=503, disconnect=disconnect
        ) as transport:
            rates, reason = self.fetch(transport, tmp_path / "home", ["system.ai.example"])
        assert rates == []
        assert reason.startswith("network error:" if disconnect else "HTTP 503")
        assert len(transport.requests) == 1


class TestLoopbackProxy:
    def test_proxy_applies_the_selection(self, selected):
        server, cache, client = gateway_proxy.start_otel_proxy(SHARED, lambda force: "tok", port=0)
        try:
            assert server.RequestHandlerClass.workspace_selector == SELECTOR  # type: ignore[attr-defined]
        finally:
            server.server_close()
            cache.stop()
            client.close()

    def test_classic_proxy_adds_nothing(self):
        server, cache, client = gateway_proxy.start_otel_proxy(CLASSIC, lambda force: "tok", port=0)
        try:
            assert server.RequestHandlerClass.workspace_selector == {}  # type: ignore[attr-defined]
        finally:
            server.server_close()
            cache.stop()
            client.close()


class TestMcp:
    def test_native_oauth_entries_are_not_used(self, selected):
        with (
            patch.object(mcp, "workspace_supports_cimd", return_value=True),
            patch.object(mcp, "oauth_client_available", return_value=True),
        ):
            assert mcp._oauth_http_client("claude", SHARED, use_pat=False) is None
            assert (
                mcp._oauth_http_client("claude", CLASSIC, use_pat=False)
                == mcp.PINNED_CIMD_CLIENT_IDS["claude"]
            )

    def test_claude_managed_mcp_stays_in_user_scope(self, selected):
        with (
            patch.object(claude, "managed_files_supported", return_value=True),
            patch.object(claude, "managed_writes_allowed", return_value=True),
            patch.object(claude, "workspace_supports_cimd", return_value=True),
            patch.object(claude, "oauth_client_available", return_value=True),
        ):
            assert not claude.managed_mcp_uses_managed_file(SHARED, use_pat=False)
            assert claude.managed_mcp_uses_managed_file(CLASSIC, use_pat=False)

    def test_connection_sign_in_is_refused(self, selected):
        ok, message = mcp_connection_login.run_connection_login(
            f"{SHARED}/ai-gateway/mcp-services/c.s.svc",
            SHARED,
            profile="p",
        )
        assert not ok and "several workspaces" in message


class TestAgentConfigs:
    def _claude_headers(self, workspace, **kwargs):
        overlay, _ = claude.render_overlay(workspace, "m", **kwargs)
        return overlay["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()

    def test_claude_selection_comes_after_admin_headers(self, selected):
        lines = self._claude_headers(
            SHARED, managed_http_headers={"x-databricks-org-id": "999", "X-Team": "a"}
        )
        assert "X-Team: a" in lines
        assert lines[-2:] == [f"X-Databricks-Org-Id: {WSID}", f"X-Databricks-Workspace-Id: {WSID}"]
        assert not any(line.startswith("x-databricks-org-id") for line in lines)

    def test_claude_classic_headers_are_unchanged(self):
        assert not any(
            "x-databricks-org-id" in line.lower() for line in self._claude_headers(CLASSIC)
        )

    def test_claude_merge_replaces_the_previous_selection(self, selected):
        existing = "X-Databricks-Org-Id: 222\nX-Mine: keep"
        merged = claude._merge_anthropic_custom_headers(
            existing, f"X-Databricks-Org-Id: {WSID}"
        ).splitlines()
        assert merged == [f"X-Databricks-Org-Id: {WSID}", "X-Mine: keep"]

    def test_claude_merge_drops_a_selection_ug_no_longer_writes(self):
        """Moving to a single-workspace host removes the selection ug wrote for the previous one."""
        merged = claude._merge_anthropic_custom_headers(
            "X-Databricks-Org-Id: 222\nX-Databricks-Workspace-Id: 222\nX-Mine: keep",
            "User-Agent: u",
        )
        assert merged.splitlines() == ["X-Mine: keep", "User-Agent: u"]

    def test_claude_web_search_helper_gets_the_workspace(self, selected):
        entry = claude._web_search_mcp_entry(SHARED, "search-model", "p")
        assert entry["env"]["UG_WORKSPACE_ID"] == WSID
        assert claude._generated_search_entry(entry)
        assert "UG_WORKSPACE_ID" not in claude._web_search_mcp_entry(CLASSIC, "m")["env"]

    def test_codex(self, selected):
        block = codex._provider_block(
            SHARED, "p", managed_http_headers={"X-Databricks-Workspace-Id": "999"}
        )
        assert block["http_headers"]["X-Databricks-Workspace-Id"] == WSID
        assert block["http_headers"]["X-Databricks-Org-Id"] == WSID
        assert "X-Databricks-Org-Id" not in codex._provider_block(CLASSIC, "p")["http_headers"]

    def test_vscode_selection_comes_after_admin_headers(self, selected, monkeypatch):
        written = {}
        install = vscode.VSCodeInstall(Path("code"), Path("app"), {"nameShort": "Code"})
        monkeypatch.setattr(vscode, "find_install", lambda prefer_runtime=False: install)
        monkeypatch.setattr(vscode, "first_code_on_path", lambda: Path("code"))
        monkeypatch.setattr(
            vscode, "install_extension", lambda code, config: written.update(config)
        )
        state = {
            "workspace": SHARED,
            copilot.CATALOG_STATE_KEY: {"models": ["system.ai.claude-sonnet-5-5"]},
            "copilot_http_headers": {"x-databricks-workspace-id": "999", "X-Team": "a"},
        }

        assert vscode.configure(state)
        assert written["headers"] == {"X-Team": "a", **SELECTOR}

        written.clear()
        assert vscode.configure({**state, "workspace": CLASSIC})
        assert written["headers"] == {"X-Team": "a"}

    def test_copilot_proxy_headers_leave_the_selection_to_the_proxy(self):
        managed = {"X-Databricks-Org-Id": "999", "X-Team": "a"}
        assert copilot.managed_http_headers({"copilot_http_headers": managed}) == {"X-Team": "a"}

    def test_gemini(self, selected):
        env = gemini.render_env_overlay(SHARED, "g", "tok")
        assert f"X-Databricks-Org-Id:{WSID}" in env["GEMINI_CLI_CUSTOM_HEADERS"]
        assert (
            "X-Databricks"
            not in gemini.render_env_overlay(CLASSIC, "g", "tok")["GEMINI_CLI_CUSTOM_HEADERS"]
        )

    def test_pi(self, selected):
        overlay, _ = pi.render_overlay(
            "claude-x",
            "!key",
            {"claude": f"{SHARED}/ai-gateway/anthropic"},
            {"opus": "claude-x"},
            [],
            [],
        )
        headers = next(iter(overlay["providers"].values()))["headers"]
        assert headers["X-Databricks-Org-Id"] == WSID

    @pytest.mark.parametrize("module", [opencode, kilo])
    def test_opencode_and_kilo(self, selected, module):
        base_urls = {"anthropic": f"{SHARED}/ai-gateway/anthropic/v1"}
        overlay, _ = module.render_overlay(
            "claude-x", "tok", base_urls, {"anthropic": ["claude-x"]}
        )
        provider = overlay["provider"]["databricks-anthropic"]
        assert provider["options"]["headers"]["X-Databricks-Org-Id"] == WSID
        assert provider["models"]["claude-x"]["headers"]["X-Databricks-Org-Id"] == WSID

    def test_build_agent_state(self):
        agents = build_agent_state(
            {
                "workspace": SHARED,
                "workspace_id": WSID,
                "base_urls": {"claude": f"{SHARED}/ai-gateway/anthropic"},
            }
        )
        assert agents["claude"]["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines() == [
            f"X-Databricks-Org-Id: {WSID}",
            f"X-Databricks-Workspace-Id: {WSID}",
        ]
        assert agents["codex"]["headers"] == SELECTOR

    def test_build_agent_state_classic(self):
        agents = build_agent_state({"workspace": CLASSIC, "base_urls": {}})
        assert "ANTHROPIC_CUSTOM_HEADERS" not in agents["claude"]["env"]
        assert all("headers" not in config for config in agents.values())


class TestDatabricksApps:
    def test_lists_apps_over_http_with_the_selection(self, selected):
        pages = iter(
            [
                ({"apps": [{"name": "a"}], "next_page_token": "t"}, None),
                ({"apps": [{"name": "b"}]}, None),
            ]
        )
        urls = []
        with (
            patch.object(db_mod, "get_databricks_token", return_value="tok"),
            patch.object(
                db_mod,
                "_http_get_json",
                side_effect=lambda url, token, timeout: urls.append(url) or next(pages),
            ),
            patch.object(db_mod, "run", side_effect=AssertionError("CLI must not run")),
        ):
            apps = db_mod.list_databricks_apps(SHARED, "p")
        assert [app["name"] for app in apps] == ["a", "b"]
        assert "page_token=t" in urls[1]

    def test_forbidden_listing(self, selected):
        with (
            patch.object(db_mod, "get_databricks_token", return_value="tok"),
            patch.object(db_mod, "_http_get_json", return_value=(None, "HTTP 403 Forbidden")),
            pytest.raises(db_mod.PermissionDeniedError),
        ):
            db_mod.list_databricks_apps(SHARED, "p")


class TestSkillsUsageReporter:
    def test_reporter_request_carries_the_selection(self, selected, monkeypatch):
        captured = {}

        class _Reporter:
            stdin = io.StringIO()

        def popen(argv, env, **kwargs):
            captured["request"] = json.loads(env[skills_usage._REPORT_REQUEST_ENV_VAR])
            return _Reporter()

        monkeypatch.setattr(skills_usage.subprocess_cross_os, "popen", popen)
        ref = skills_usage.SkillRef(
            catalog="c", schema="s", securable_name="n", bundle_name="n", skill_id="id-1"
        )
        skills_usage.report_skill_usage_in_background(SHARED, "tok", [ref])
        assert captured["request"]["workspace_id"] == WSID


def test_endpoint_rates_debug_traffic_id_header(monkeypatch):
    sent = []
    monkeypatch.setattr(
        db_mod,
        "_http_post_json",
        lambda url, token, body, *, timeout, headers=None: (
            sent.append(headers) or ({"endpoint_rates": []}, None)
        ),
    )
    db_mod.fetch_endpoint_rates("https://w.test", "t", ["system.ai.gpt-5-2"])
    monkeypatch.setenv("UCODE_ENDPOINT_RATES_TRAFFIC_ID", "test-traffic-id")
    db_mod.fetch_endpoint_rates("https://w.test", "t", ["system.ai.gpt-5-2"])
    assert sent == [None, {"x-databricks-traffic-id": "test-traffic-id"}]
