"""End-to-end integration tests, including workspace-backed agent journeys.

Run with:
    UCODE_TEST_WORKSPACE=https://your-workspace.databricks.com uv run pytest tests/test_e2e.py -v

Workspace-backed tests skip when the env var is not set. The Genie configure and
launch journey also runs offline with simulated external dependencies. Agent-launch
tests skip per-agent/model when the binary is not installed or no models are available.
"""

from __future__ import annotations

import atexit
import dataclasses
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib import error as urllib_error
from urllib import request as urllib_request

import pytest
from typer.testing import CliRunner

from tests import home_isolation
from tests.conftest import e2e_state_for, write_fake_executable
from tests.e2e_diagnostics import sanitize
from tests.opencode_diagnostics import opencode_succeeded, run_opencode
from tests.pi_timeout_diagnostics import run_pi_validation
from ucode.agents.request_tags import request_tags_header_value
from ucode.constants import AI_GATEWAY_REQUEST_TAGS_ENV_VAR, AI_GATEWAY_REQUEST_TAGS_HEADER
from ucode.databricks import (
    MESSAGES_TRANSLATED_PROVIDER_TYPES,
    build_shared_base_urls,
    build_tool_base_url,
    claude_translated_targets,
    discover_model_services,
    fetch_codex_models,
    fetch_gemini_models,
    fetch_unity_gateway_claude_models,
    has_valid_databricks_auth,
    is_model_provider_feature_unavailable,
    list_model_provider_services,
    list_tool_provider_services,
    probe_unity_gateway_capabilities,
    service_usable_for_tool,
    workspace_hostname,
)
from ucode.os_compatibility import subprocess_cross_os
from ucode.ui import normalize_workspace_url

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ws() -> str:
    raw = os.environ.get("UCODE_TEST_WORKSPACE", "").strip().rstrip("/")
    return normalize_workspace_url(raw) if raw else ""


def _skip_if_no_workspace():
    if not _ws():
        pytest.skip("Set UCODE_TEST_WORKSPACE=https://... to run E2E tests")


@pytest.fixture(autouse=True)
def _real_command_resolution(_isolate_ucode_state, monkeypatch):
    # Unit tests stub out Windows shim lookup; live tests need the installed agent CLIs.
    monkeypatch.setattr(subprocess_cross_os, "shutil", shutil)


def _set_launch_case_tag(monkeypatch) -> str:
    """Set one fresh per-attempt case tag, preserving valid inherited tags.

    The single case-tag mechanism for every launch test: the tag sent to the
    gateway equals the ID printed in diagnostics and failure messages.
    """
    case_id = secrets.token_hex(12)
    inherited_tags = json.loads(request_tags_header_value(os.environ) or "{}")
    monkeypatch.setenv(
        AI_GATEWAY_REQUEST_TAGS_ENV_VAR,
        json.dumps({**inherited_tags, "ug_ci_case": case_id}),
    )
    print(f"ug_ci_case={case_id}", flush=True)
    return case_id


@pytest.fixture(autouse=True)
def _launch_case_tag(request, monkeypatch):
    if request.node.originalname not in _PER_MODEL_CASES and request.node.cls not in (
        TestOpencodeLaunch,
        TestGeminiAuthRecovery,
    ):
        return
    return _set_launch_case_tag(monkeypatch)


def _run_agent(
    cmd: list[str], env: dict | None = None, timeout: int = 60, *, pi_case=None
) -> subprocess.CompletedProcess:
    # The cross-OS helper resolves npm `.cmd` shims, which CreateProcess can't run by bare name.
    try:
        if pi_case is not None:
            return run_pi_validation(
                cmd, env if env is not None else dict(os.environ), timeout, *pi_case
            )
        return subprocess_cross_os.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        for name, output in (("stdout", exc.stdout), ("stderr", exc.stderr)):
            text = sanitize(_timeout_output(output), env or dict(os.environ))
            print(f"partial {name}: {text[-4000:]!r}", file=sys.stderr, flush=True)
        raise


def _timeout_output(output: str | bytes | None) -> str:
    """Partial output from TimeoutExpired is bytes on POSIX but already text on Windows."""
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    return output or ""


def _safe_claude_launch_output(output: str | bytes | None, env: dict[str, str]) -> str:
    text = sanitize(_timeout_output(output), env)
    if len(text) > 4000:
        return text[:2000] + " ... " + text[-2000:]
    return text


def _codex_home_outside_tmp() -> Path:
    """Create a fresh CODEX_HOME under the user's home dir, registered for cleanup at exit.

    pytest's ``tmp_path`` lives under ``/tmp``; codex (>=0.134) refuses to create its helper
    binaries when ``CODEX_HOME`` is under a temporary dir, so launching codex from ``tmp_path``
    fails before doing anything. Rooting CODEX_HOME under ``$HOME`` sidesteps that guard."""
    home = Path(tempfile.mkdtemp(prefix=".ucode-e2e-codex-", dir=Path.home()))
    atexit.register(shutil.rmtree, home, ignore_errors=True)
    return home


def _run_gemini_gateway_smoke(workspace: str, model: str, token: str) -> str:
    """Call the Gemini gateway directly with a text-only prompt.

    This keeps auth recovery coverage focused on the recovered Databricks token
    instead of Gemini CLI's separate tool-calling request shape.
    """
    url = f"{build_tool_base_url('gemini', workspace)}/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [
            {"role": "user", "parts": [{"text": "say hi in 5 words or less"}]},
        ],
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    tags = request_tags_header_value(os.environ)
    if tags:
        headers[AI_GATEWAY_REQUEST_TAGS_HEADER] = tags
    case_id = json.loads(tags or "{}").get("ug_ci_case", "unavailable")
    context = f"model={model} ug_ci_case={case_id}"
    req = urllib_request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    timeout_seconds = 30
    try:
        with urllib_request.urlopen(req, timeout=timeout_seconds) as response:
            body = response.read().decode("utf-8")
    except urllib_error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        raise AssertionError(
            f"Gemini gateway smoke failed: {context} HTTP {exc.code}: {body[:500]}"
        ) from exc
    except (TimeoutError, urllib_error.URLError) as exc:
        if isinstance(exc, urllib_error.URLError) and not isinstance(exc.reason, TimeoutError):
            raise
        # Matches the e2e shards' `--only-rerun 'timed out after [0-9]+s'`, so a slow live
        # model gets the same single rerun as the CLI launch tests.
        raise AssertionError(
            f"Gemini gateway smoke for {context} timed out after {timeout_seconds}s"
        ) from exc

    data = json.loads(body)
    return data.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "")


def _launchable_model_items(models: dict) -> list[tuple[str, str]]:
    return [(family, model_id) for family, model_id in models.items() if model_id]


# ---------------------------------------------------------------------------
# Databricks auth / token
# ---------------------------------------------------------------------------


class TestDatabricksAuth:
    def test_has_valid_auth(self, e2e_workspace):
        assert has_valid_databricks_auth(e2e_workspace), (
            "No valid Databricks auth found. Run `databricks auth login` first."
        )

    def test_get_token_returns_non_empty_string(self, e2e_token):
        assert isinstance(e2e_token, str) and len(e2e_token) > 10


# ---------------------------------------------------------------------------
# Unity Gateway probe
# ---------------------------------------------------------------------------


class TestUnityGateway:
    def test_probe_unity_gateway_capabilities_does_not_raise(self, e2e_workspace, e2e_token):
        probe_unity_gateway_capabilities(e2e_workspace, e2e_token)

    def test_workspace_hostname_resolves(self, e2e_workspace):
        hostname = workspace_hostname(e2e_workspace)
        assert "." in hostname


# ---------------------------------------------------------------------------
# Model discovery
# ---------------------------------------------------------------------------


class TestModelDiscovery:
    def test_fetch_claude_models_returns_dict(self, e2e_workspace, e2e_token):
        models = fetch_unity_gateway_claude_models(e2e_workspace, e2e_token)
        assert isinstance(models, dict)
        assert models, "No Claude models found — is the Anthropic route enabled on this workspace?"

    def test_fetch_gemini_models_returns_list(self, e2e_workspace, e2e_token):
        models = fetch_gemini_models(e2e_workspace, e2e_token)
        assert isinstance(models, list)

    def test_fetch_codex_models_returns_list(self, e2e_workspace, e2e_token):
        models = fetch_codex_models(e2e_workspace, e2e_token)
        assert isinstance(models, list)


# ---------------------------------------------------------------------------
# Model Provider Services discovery
# ---------------------------------------------------------------------------


class TestModelProviderServicesDiscovery:
    def test_list_returns_services_or_skips_when_feature_off(self, e2e_workspace, e2e_token):
        services, reason = list_model_provider_services(e2e_workspace, e2e_token)
        if is_model_provider_feature_unavailable(reason):
            pytest.skip("Model Provider Service feature not enabled on this workspace")
        assert reason is None, f"listing failed: {reason}"
        assert isinstance(services, list)
        for svc in services:
            assert set(svc) >= {"name", "provider_type", "targets", "allow_all_targets"}
            # Names are stripped of the `model-provider-services/` API prefix.
            assert svc["name"] and "/" not in svc["name"]

    def test_tool_filter_matches_provider_type(self, e2e_workspace, e2e_token, capsys):
        services, reason = list_model_provider_services(e2e_workspace, e2e_token)
        if is_model_provider_feature_unavailable(reason):
            pytest.skip("Model Provider Service feature not enabled on this workspace")
        assert reason is None
        claude_names, _ = list_tool_provider_services("claude", e2e_workspace, e2e_token)
        warning = " ".join(capsys.readouterr().out.split())
        codex_names, _ = list_tool_provider_services("codex", e2e_workspace, e2e_token)
        usable = {s["name"]: s for s in services if service_usable_for_tool("claude", s)}
        translated = {
            name
            for name, s in usable.items()
            if s["provider_type"] in MESSAGES_TRANSLATED_PROVIDER_TYPES
        }

        # claude routes through Anthropic and Bedrock services (Bedrock only when it exposes
        # Claude models), and OpenAI services the gateway translates for it; codex through OpenAI.
        assert set(claude_names) - translated == set(usable) - translated
        assert set(claude_names) <= set(usable)
        for name in set(claude_names) & translated:
            # A kept OpenAI or Azure OpenAI service was either served, which discovery cached, or
            # named in the warning because its listing failed.
            if f"'{name}'" in warning:
                continue
            targets, reason = claude_translated_targets(
                e2e_workspace, e2e_token, name, usable[name]
            )
            assert targets and reason is None, (name, reason)
        assert set(codex_names) == {
            s["name"] for s in services if service_usable_for_tool("codex", s)
        }


# ---------------------------------------------------------------------------
# URL builders
# ---------------------------------------------------------------------------


class TestUrlBuilders:
    def test_codex_url_contains_workspace(self, e2e_workspace):
        assert e2e_workspace in build_tool_base_url("codex", e2e_workspace)

    def test_claude_url_contains_workspace(self, e2e_workspace):
        assert e2e_workspace in build_tool_base_url("claude", e2e_workspace)

    def test_shared_base_urls_all_tools(self, e2e_workspace):
        urls = build_shared_base_urls(e2e_workspace)
        for tool in ("codex", "claude", "gemini", "opencode", "copilot", "pi"):
            assert tool in urls


# ---------------------------------------------------------------------------
# State round-trip
# ---------------------------------------------------------------------------


class TestStateRoundTrip:
    def test_configure_shared_state_and_reload(
        self, tmp_path, monkeypatch, e2e_state, e2e_workspace
    ):
        import ucode.config_io as config_io_mod
        import ucode.state as state_mod
        from ucode.state import load_state, save_state

        monkeypatch.setattr(state_mod, "STATE_PATH", tmp_path / "state.json")
        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)

        save_state(e2e_state)
        loaded = load_state()
        assert loaded["workspace"] == e2e_workspace
        assert loaded["claude_models"] == e2e_state["claude_models"]
        assert loaded["base_urls"]["codex"] == f"{e2e_workspace}/ai-gateway/codex/v1"


# ---------------------------------------------------------------------------
# Configure flow with user-selected subset
# ---------------------------------------------------------------------------
#
# Verifies that when the user picks a subset in the multi-select prompt,
# only those tools get configured and previously-configured tools are
# preserved in state["available_tools"].
# ---------------------------------------------------------------------------


class TestConfigureSubset:
    def _redirect_config_paths(self, monkeypatch, tmp_path):
        """Redirect every agent's config path into tmp_path so the test
        doesn't touch the developer's real ~/.codex, ~/.claude, etc."""
        import ucode.config_io as config_io_mod
        from ucode.agents import claude, codex, copilot, gemini, opencode, pi

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)

        codex_dir = tmp_path / "codex_home" / ".codex"
        codex_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", codex_dir / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "codex.backup.toml")

        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "claude-settings.json")
        monkeypatch.setattr(claude, "CLAUDE_BACKUP_PATH", tmp_path / "claude.backup.json")

        monkeypatch.setattr(gemini, "GEMINI_ENV_PATH", tmp_path / "gemini-ucode.env")
        monkeypatch.setattr(gemini, "GEMINI_BACKUP_PATH", tmp_path / "gemini.backup")

        monkeypatch.setattr(opencode, "OPENCODE_CONFIG_PATH", tmp_path / "opencode.json")
        monkeypatch.setattr(opencode, "OPENCODE_BACKUP_PATH", tmp_path / "opencode.backup.json")

        monkeypatch.setattr(copilot, "COPILOT_ENV_PATH", tmp_path / ".copilot-env")
        monkeypatch.setattr(copilot, "COPILOT_BACKUP_PATH", tmp_path / "copilot.backup")

        monkeypatch.setattr(pi, "PI_CONFIG_PATH", tmp_path / "pi-models.json")
        monkeypatch.setattr(pi, "PI_BACKUP_PATH", tmp_path / "pi-models.backup.json")

        return codex_dir / "ucode.config.toml"

    def test_only_picks_codex_writes_only_codex_config(self, tmp_path, monkeypatch, e2e_workspace):
        """User selects only codex → only codex's config file is written and
        state['available_tools'] contains exactly ['codex']."""
        import ucode.cli as cli_mod
        import ucode.state as state_mod
        from ucode.state import load_state

        codex_path = self._redirect_config_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(state_mod, "STATE_PATH", tmp_path / "state.json")
        # Don't actually run `databricks auth login`; the developer running
        # this suite is already authenticated.
        monkeypatch.setattr("ucode.cli.run_databricks_login", lambda ws, profile=None: None)
        # Skip the workspace prompt and the multi-select picker.
        monkeypatch.setattr(
            cli_mod, "_prompt_for_configuration", lambda tool=None: (e2e_workspace, None)
        )
        monkeypatch.setattr(cli_mod, "prompt_for_tools", lambda available: ["codex"])
        # Skip binary install; we're testing the selection plumbing, not the agent binaries themselves.
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda tool, **kwargs: True)
        # Answer the provider picker; "databricks" keeps the Databricks path.
        monkeypatch.setattr(cli_mod, "prompt_for_selection", lambda prompt, options: "databricks")

        rc = cli_mod.configure_workspace_command()
        assert rc == 0
        assert codex_path.exists(), "codex config should have been written"
        assert not (tmp_path / "claude-settings.json").exists(), "claude config should NOT exist"
        assert not (tmp_path / "gemini-ucode.env").exists(), "gemini env should NOT exist"
        assert not (tmp_path / "opencode.json").exists(), "opencode config should NOT exist"
        assert not (tmp_path / ".copilot-env").exists(), "copilot env should NOT exist"
        assert not (tmp_path / "pi-models.json").exists(), "pi config should NOT exist"

        state = load_state()
        assert state["available_tools"] == ["codex"]

    def test_rerun_with_different_pick_preserves_previous(
        self, tmp_path, monkeypatch, e2e_workspace
    ):
        """First run picks codex; second run picks claude. State should end
        up with both tools in available_tools (the un-picked codex is not
        dropped on the second run)."""
        import ucode.cli as cli_mod
        import ucode.state as state_mod
        from ucode.state import load_state

        self._redirect_config_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(state_mod, "STATE_PATH", tmp_path / "state.json")
        monkeypatch.setattr("ucode.cli.run_databricks_login", lambda ws, profile=None: None)
        monkeypatch.setattr(
            cli_mod, "_prompt_for_configuration", lambda tool=None: (e2e_workspace, None)
        )
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda tool, **kwargs: True)
        # Answer the provider picker; "databricks" keeps the Databricks path.
        monkeypatch.setattr(cli_mod, "prompt_for_selection", lambda prompt, options: "databricks")

        # First run: pick codex.
        monkeypatch.setattr(cli_mod, "prompt_for_tools", lambda available: ["codex"])
        assert cli_mod.configure_workspace_command() == 0
        assert load_state()["available_tools"] == ["codex"]

        # Claude needs to be available on this workspace for the second run
        # to be a meaningful test.
        from ucode.databricks import fetch_unity_gateway_claude_models, get_databricks_token

        token = get_databricks_token(e2e_workspace)
        if not fetch_unity_gateway_claude_models(e2e_workspace, token):
            pytest.skip("No Claude models on this workspace; can't test multi-tool merge.")

        # Second run: pick claude only. Codex should remain in available_tools.
        monkeypatch.setattr(cli_mod, "prompt_for_tools", lambda available: ["claude"])
        assert cli_mod.configure_workspace_command() == 0
        assert set(load_state()["available_tools"]) == {"codex", "claude"}

    def test_empty_pick_returns_zero_and_writes_nothing(self, tmp_path, monkeypatch, e2e_workspace):
        """User unchecks everything in the picker → no config files are
        written and the command exits 0."""
        import ucode.cli as cli_mod
        import ucode.state as state_mod

        codex_path = self._redirect_config_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(state_mod, "STATE_PATH", tmp_path / "state.json")
        monkeypatch.setattr("ucode.cli.run_databricks_login", lambda ws, profile=None: None)
        monkeypatch.setattr(
            cli_mod, "_prompt_for_configuration", lambda tool=None: (e2e_workspace, None)
        )
        monkeypatch.setattr(cli_mod, "prompt_for_tools", lambda available: [])
        install_calls: list[str] = []
        monkeypatch.setattr(
            cli_mod,
            "install_tool_binary",
            lambda tool, **kwargs: install_calls.append(tool) or True,
        )

        rc = cli_mod.configure_workspace_command()
        assert rc == 0
        assert not codex_path.exists()
        assert install_calls == [], "no tool binaries should be installed when nothing is picked"


class TestGenieConfigureLaunch:
    @pytest.mark.parametrize("mixed", [False, True])
    def test_configure_and_launch_with_workspace_mcp_and_skill(self, tmp_path, monkeypatch, mixed):
        """Configure and launch Genie with isolated, simulated Databricks dependencies.

        The real UG CLI writes an MCP registration and downloaded skill. A fake
        Genie executable reads those files and reports its received launch args.
        This does not exercise Genie inference or a live workspace.
        """
        import ucode.cli as cli_mod
        import ucode.launcher as launcher
        import ucode.mcp as mcp
        import ucode.skills_download as skills
        from ucode.agents import genie
        from ucode.skills_api import SkillRef
        from ucode.state import save_state

        workspace = "https://workspace.example.com"
        profile = "test-oauth"
        home = tmp_path / "home"
        home.mkdir()
        genie_home = home / ".genie"
        genie_home.mkdir()
        (genie_home / "config.toml").write_text(
            '[workspaces]\ndefault_workspace_profile = "native-choice"\n'
        )
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        write_fake_executable(
            bin_dir,
            "genie",
            "import tomllib\n"
            'home = Path(os.environ["GENIE_HOME"])\n'
            'config = tomllib.loads((home / "config.toml").read_text())\n'
            'print(json.dumps({"profile": config["workspaces"]["default_workspace_profile"], '
            '"mcp": config["mcp_servers"]["workspace-data"], '
            '"skill": (home / "skills" / "sample" / "SKILL.md").read_text(), '
            '"args": sys.argv[1:]}))\n',
        )
        monkeypatch.setattr(Path, "home", lambda: home)
        monkeypatch.setenv("GENIE_HOME", str(genie_home))
        monkeypatch.setenv("UG_SKIP_OS_SETTINGS", "1")
        monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
        monkeypatch.setattr(genie, "SETUP_STATE_PATH", tmp_path / ".ucode" / "genie-setup.json")
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(cli_mod, "resolve_workspace", lambda value: value)
        monkeypatch.setattr(
            cli_mod, "_parse_profile_option", lambda *args, **kwargs: [(workspace, profile)]
        )
        monkeypatch.setattr(
            cli_mod,
            "_configure_shared_workspace_states",
            lambda entries, *args, **kwargs: [
                cli_mod.configure_shared_state(
                    workspace, profile=profile, tools=[], skip_preflight=True
                )
            ],
        )
        managed = {"mcp_servers": {"enabled": True}, "skills": {"enabled": True}}
        policy_queries = []
        monkeypatch.setattr(
            cli_mod,
            "_refresh_configured_policy",
            lambda *args: (policy_queries.append(True) or managed, False),
        )
        if mixed:
            monkeypatch.setattr(cli_mod, "check_gateway_endpoint", lambda *args: True)
            monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *args, **kwargs: True)
            monkeypatch.setattr(cli_mod, "_sync_claude_cowork_plugin", lambda *args, **kwargs: None)

            def configure_models(state, tools, **kwargs):
                state["available_tools"] = tools
                state["last_configured_tools"] = tools
                save_state(state)
                return state

            monkeypatch.setattr(cli_mod, "configure_selected_tools", configure_models)
        monkeypatch.setattr(mcp, "ensure_databricks_auth", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            mcp,
            "_resolve_managed_mcp_servers",
            lambda selector, host, selected_profile, clients: [
                {"name": "workspace-data", "url": f"{host}/mcp", "clients": clients}
            ],
        )
        ref = SkillRef("main", "default", "sample", "sample")
        monkeypatch.setattr(skills, "get_databricks_token", lambda *args: "test-token")
        monkeypatch.setattr(skills, "_resolve_managed_skills", lambda *args: ([ref], {ref.fqn}))
        monkeypatch.setattr(
            skills,
            "_fetch_bundles",
            lambda *args, **kwargs: {ref.fqn: ({"SKILL.md": b"sample skill"}, None)},
        )
        monkeypatch.setattr(skills, "report_skill_usage_in_background", lambda *args: None)
        launches = []
        monkeypatch.setattr(
            launcher, "exec_or_spawn", lambda argv: launches.append(_run_agent(argv))
        )

        runner = CliRunner()
        configured = runner.invoke(
            cli_mod.app,
            ["configure", "--agents", "claude,genie" if mixed else "genie", "--profile", profile],
        )
        assert configured.exit_code == 0, configured.output
        assert policy_queries == [True]
        launched = runner.invoke(cli_mod.app, ["genie", "resume", "--last"])
        assert launched.exit_code == 0, launched.output
        assert len(launches) == 1
        assert launches[0].returncode == 0, launches[0].stderr
        observed = json.loads(launches[0].stdout)
        assert observed["profile"] == "native-choice"
        assert observed["args"] == ["resume", "--last"]
        assert observed["skill"] == "sample skill"
        mcp_args = observed["mcp"]["args"]
        assert mcp_args[mcp_args.index("--host") + 1] == workspace
        assert mcp_args[mcp_args.index("--profile") + 1] == profile

        reverted = runner.invoke(cli_mod.app, ["revert"])
        assert reverted.exit_code == 0, reverted.output
        import tomllib

        after = tomllib.loads((genie_home / "config.toml").read_text())
        assert after["workspaces"]["default_workspace_profile"] == "native-choice"
        assert "workspace-data" not in after.get("mcp_servers", {})
        # UG revert leaves downloaded skills in place, as it does for other agents.
        assert (genie_home / "skills/sample/SKILL.md").read_text() == "sample skill"


# ---------------------------------------------------------------------------
# Agent launch tests — one test per (agent, model)
# ---------------------------------------------------------------------------
#
# Each test:
#   1. Writes the agent config for the specific model
#   2. Runs the binary with the validate_cmd prompt
#   3. Asserts exit code 0 and non-empty stdout
#
# Tests are skipped when the binary is not installed or no models are available.
# ---------------------------------------------------------------------------

# Model exclusions live here so a temporary outage can be scoped consistently
# across every harness that exercises the affected model.
E2E_MODEL_SKIP_HARNESSES: dict[str, frozenset[str]] = {
    # Codex nano is unreliably slow and exceeds the E2E timeout.
    "gpt-5-4-nano": frozenset({"codex"}),
    # The CI OpenAI project cannot serve this snapshot in its geography.
    "gpt-5-3-codex": frozenset({"codex", "pi"}),
    # Bedrock Grok rejects request/tool shapes from these harnesses.
    "grok": frozenset({"codex", "pi"}),
    # gpt-oss rejects Codex's `parallel_tool_calls` on the Responses API.
    "gpt-oss": frozenset({"codex"}),
    # These Gemini endpoints hang OpenCode well past its E2E timeout.
    "gemini-3-1-flash-lite": frozenset({"opencode"}),
    "gemini-3-7-flash": frozenset({"opencode"}),
    # Not yet tried in Copilot on the Responses API.
    "-codex": frozenset({"copilot"}),
}


def _model_is_skipped(model: str, harness: str) -> bool:
    normalized = model.lower()
    return any(
        fragment in normalized and harness in harnesses
        for fragment, harnesses in E2E_MODEL_SKIP_HARNESSES.items()
    )


def _require_binary(binary: str):
    if not shutil.which(binary):
        pytest.skip(f"`{binary}` is not installed")


def _require_supported_copilot(env: dict[str, str]) -> None:
    """Apply the minimum version `ug copilot` enforces to a test that runs Copilot directly.

    Copilot self-updates into a per-user cache, so its version depends on HOME: ask with the
    launch environment. Fail rather than skip, which would hide that no model was exercised."""
    from ucode.agents import copilot

    # ug lets an unreadable version through at launch; a test shouldn't.
    probe = _run_agent(["copilot", "--version"], env=env, timeout=30)
    version = copilot._parse_version(probe.stdout)
    if probe.returncode != 0 or version is None:
        pytest.fail(
            f"Could not read the Copilot CLI version: rc={probe.returncode} "
            f"stdout={probe.stdout[:300]!r} stderr={probe.stderr[:300]!r}"
        )
    if version_error := copilot.minimum_version_error(".".join(map(str, version))):
        pytest.fail(version_error)


# ---------------------------------------------------------------------------
# Per-model parametrization
# ---------------------------------------------------------------------------
# The live catalog is shared by every PR, so one misbehaving model must fail only its own case.
# Each ``*_per_model`` launch test is parametrized over its catalog at collection time via
# ``pytest_generate_tests``; ``e2e_state_for`` caches the fetch so the fixture reuses it.


@dataclasses.dataclass(frozen=True)
class _CatalogFetchError:
    """Placeholder case for a catalog that could not be fetched; the test body fails with it."""

    message: str


def _codex_launch_models(state: dict) -> list[str]:
    return [m for m in (state.get("codex_models") or []) if not _model_is_skipped(m, "codex")]


def _claude_launch_models(state: dict) -> list[tuple[str, str]]:
    return _launchable_model_items(state.get("claude_models") or {})


def _gemini_launch_models(state: dict) -> list[str]:
    return state.get("gemini_models") or []


def _opencode_launch_models(state: dict) -> list[tuple[str, str]]:
    return TestOpencodeLaunch()._all_models(state)


def _copilot_launch_models(state: dict) -> list[tuple[str, str]]:
    from ucode.agents import copilot

    # Models Copilot has no wire API for are left out of the catalog, as the launch always did.
    return [
        (family, model)
        for family, model in TestCopilotLaunch()._all_models(state)
        if copilot.build_copilot_catalog([model], listed=state.get("copilot_listed_models") or [])
    ]


def _pi_launch_models(state: dict) -> list[tuple[str, str]]:
    return TestPiLaunch()._all_models(state)


# test function name -> (catalog -> model cases, "No ..." message when the catalog is empty)
_PER_MODEL_CASES = {
    "test_launch_codex_per_model": (_codex_launch_models, "No Codex models available"),
    "test_launch_claude_per_model": (
        _claude_launch_models,
        "No launchable Claude models available",
    ),
    "test_launch_gemini_per_model": (_gemini_launch_models, "No Gemini models available"),
    "test_launch_opencode_per_model": (_opencode_launch_models, "No OpenCode models available"),
    "test_launch_copilot_per_model": (
        _copilot_launch_models,
        "No Copilot-compatible models available",
    ),
    "test_launch_pi_per_model": (_pi_launch_models, "No Pi-compatible models available"),
}


def _case_id(case) -> str:
    return "-".join(case) if isinstance(case, tuple) else case


def _per_model_params(lister, empty_message: str) -> list:
    workspace = _ws()
    if not workspace:
        return [
            pytest.param(
                None,
                id="no-workspace",
                marks=pytest.mark.skip(
                    reason="Set UCODE_TEST_WORKSPACE=https://... to run E2E tests"
                ),
            )
        ]
    try:
        cases = lister(e2e_state_for(workspace))
    except Exception as exc:  # an auth/catalog outage must stay red, not vanish at collection
        error = _CatalogFetchError(f"{type(exc).__name__}: {exc}")
        return [pytest.param(error, id="catalog-fetch-error")]
    if not cases:
        return [pytest.param(None, id="no-models", marks=pytest.mark.skip(reason=empty_message))]
    return [pytest.param(case, id=_case_id(case)) for case in cases]


def pytest_generate_tests(metafunc):
    entry = _PER_MODEL_CASES.get(metafunc.function.__name__)
    if entry is not None and "model_case" in metafunc.fixturenames:
        metafunc.parametrize("model_case", _per_model_params(*entry))


def _fail_on_catalog_error(model_case) -> None:
    if isinstance(model_case, _CatalogFetchError):
        pytest.fail(f"Could not fetch the model catalog for this workspace: {model_case.message}")


class TestCodexLaunch:
    """Run codex against every available codex model."""

    def test_launch_codex_per_model(
        self, model_case, tmp_path, monkeypatch, e2e_state, e2e_workspace
    ):
        """One case per codex model (see ``_PER_MODEL_CASES``)."""
        import ucode.config_io as config_io_mod
        from ucode.agents import codex

        _fail_on_catalog_error(model_case)
        model = model_case
        _require_binary("codex")

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        config_dir = _codex_home_outside_tmp() / ".codex"
        config_dir.mkdir(parents=True)
        config_path = config_dir / "ucode.config.toml"
        backup_path = tmp_path / "codex-config.backup.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", backup_path)

        timeout_seconds = int(os.environ.get("UCODE_E2E_AGENT_TIMEOUT", "60"))
        state = {**e2e_state, "workspace": e2e_workspace}
        with pytest.MonkeyPatch().context() as mp:
            mp.setattr("ucode.state.save_state", lambda s: None)
            codex.write_tool_config(state, model)

        cmd = codex.validate_cmd("codex")
        # By default, ug uses the default model of the harness.
        # Instead, pin Codex to use the specified model.
        cmd[1:1] = ["--model", codex.codex_model_id(model)]
        try:
            result = _run_agent(
                cmd,
                env={**os.environ, "CODEX_HOME": str(config_dir)},
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            pytest.fail(f"model={model} timed out after {timeout_seconds}s")

        if (
            result.returncode != 0
            or not result.stdout.strip()
            or f"model: {codex.codex_model_id(model)}\n" not in result.stderr
        ):
            # Keep a generous tail of stderr. codex-cli logs a non-fatal model-listing error
            # first and the actual cause last, so a short prefix reports the wrong problem —
            # at 200 chars the geography failure above read as a `/v1/models` routing error.
            pytest.fail(
                f"Codex launch failure: model={model} rc={result.returncode} "
                f"stdout={result.stdout[-500:]!r} stderr={result.stderr[-1500:]!r}"
            )

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows ProgramData config.toml check")
    @pytest.mark.skipif(
        home_isolation.HOME is not None,
        reason="writes %ProgramData%, which the machine-wide guard blocks without a workspace",
    )
    def test_windows_programdata_config_toml_loaded_by_codex(self):
        """Verify Windows Codex reads ``%ProgramData%\\OpenAI\\Codex\\config.toml`` with no user config."""
        from ucode.managed_files import windows_codex_system_config_path

        _require_binary("codex")
        cfg_path = windows_codex_system_config_path()
        assert not cfg_path.exists(), f"{cfg_path} must not exist before the test"
        config_dir = _codex_home_outside_tmp() / ".codex"
        config_dir.mkdir(parents=True)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            cfg_path.write_text(
                '[mcp_servers.ug-system-config-probe]\nurl = "https://example.invalid/mcp"\n',
                encoding="utf-8",
            )
            result = _run_agent(
                ["codex", "mcp", "list"],
                env={**os.environ, "CODEX_HOME": str(config_dir)},
                timeout=60,
            )
        finally:
            cfg_path.unlink(missing_ok=True)
        assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
        lines = [ln for ln in result.stdout.splitlines() if "ug-system-config-probe" in ln]
        assert lines and any("enabled" in ln.lower() for ln in lines), result.stdout


class TestClaudeLaunch:
    """Run claude against every available claude model (sonnet, opus, haiku)."""

    def test_launch_claude_per_model(
        self,
        model_case,
        tmp_path,
        monkeypatch,
        e2e_state,
        e2e_workspace,
        e2e_token,
        _launch_case_tag=None,
    ):
        import ucode.config_io as config_io_mod
        from ucode.agents import claude

        _fail_on_catalog_error(model_case)
        family, model_id = model_case
        _require_binary("claude")

        # Use an isolated config dir so the claude subprocess never reads or
        # writes ~/.claude/settings.json during this test.
        config_dir = tmp_path / "claude_config"
        config_dir.mkdir()
        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", config_dir / "settings.json")
        monkeypatch.setattr(claude, "CLAUDE_BACKUP_PATH", tmp_path / "claude-settings.backup.json")

        base_url = build_tool_base_url("claude", e2e_workspace)
        case_id = _launch_case_tag or _set_launch_case_tag(monkeypatch)

        with pytest.MonkeyPatch().context() as mp:
            mp.setattr("ucode.state.save_state", lambda s: None)
            claude.write_tool_config({**e2e_state, "workspace": e2e_workspace}, model_id)

        env = {
            **os.environ,
            "CLAUDE_CONFIG_DIR": str(config_dir),
            "ANTHROPIC_MODEL": model_id,
            "ANTHROPIC_BASE_URL": base_url,
            "ANTHROPIC_API_KEY": e2e_token,
        }
        # Keep repository instructions out of the greeting smoke test.
        monkeypatch.chdir(tmp_path)
        cmd = claude.validate_cmd("claude")
        try:
            result = _run_agent(cmd, env=env, timeout=90)
        except subprocess.TimeoutExpired as exc:
            pytest.fail(
                f"Claude launch failure: family={family} model={model_id} ug_ci_case={case_id} "
                f"TimeoutExpired after 90s stdout={_safe_claude_launch_output(exc.stdout, env)!r} "
                f"stderr={_safe_claude_launch_output(exc.stderr, env)!r}",
                pytrace=False,
            )
        combined = (result.stdout + result.stderr).strip()
        if result.returncode != 0 or not combined:
            pytest.fail(
                f"Claude launch failure: family={family} model={model_id} rc={result.returncode} "
                f"ug_ci_case={case_id} stdout={_safe_claude_launch_output(result.stdout, env)!r} "
                f"stderr={_safe_claude_launch_output(result.stderr, env)!r}",
                pytrace=False,
            )


# The gateway accepts MINIMAL for these models and rejects it for 3.6 Flash (PR #2133),
# so both the Gemini CLI and OpenCode caps share the set.
_GEMINI_MINIMAL_MODELS = frozenset(
    {"system.ai.gemini-3-5-flash", "system.ai.gemini-3-1-flash-lite"}
)


def _configure_gemini_minimal_thinking(settings_path: Path) -> None:
    """Append LOW/MINIMAL thinking overrides to the Gemini CLI's test settings."""
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    overrides = settings.setdefault("modelConfigs", {}).setdefault("customOverrides", [])
    for match, level in (
        ({"overrideScope": "core"}, "LOW"),
        *(({"model": model}, "MINIMAL") for model in sorted(_GEMINI_MINIMAL_MODELS, reverse=True)),
    ):
        overrides.append(
            {
                "match": match,
                "modelConfig": {
                    "generateContentConfig": {"thinkingConfig": {"thinkingLevel": level}}
                },
            }
        )
    settings_path.write_text(json.dumps(settings), encoding="utf-8")


def _configure_opencode_minimal_thinking(config_path: Path) -> None:
    """Set the lowest thinking level for every managed OpenCode model in its config.

    Gemini gets ``thinkingLevel`` (MINIMAL only where the gateway accepts it). The
    ``databricks-anthropic`` and ``databricks-oss`` providers (the Anthropic Messages
    provider for Claude, and the OpenAI-compatible Responses provider for GPT and
    open-weight models) get no thinking field: captured default requests show OpenCode
    sends no thinking there, which is already the lowest level, and some Claude models
    reject budget thinking outright — so OpenCode's defaults stay in place.
    """
    config = json.loads(config_path.read_text(encoding="utf-8"))
    providers = config.get("provider", {})
    for model_id, entry in providers.get("databricks-google", {}).get("models", {}).items():
        if model_id.lower().endswith("-image"):
            continue
        thinking = entry.setdefault("options", {}).setdefault("thinkingConfig", {})
        thinking["thinkingLevel"] = "minimal" if model_id in _GEMINI_MINIMAL_MODELS else "low"
    config_path.write_text(json.dumps(config), encoding="utf-8")


class TestGeminiLaunch:
    """Run the real Gemini CLI against every available gemini model."""

    def test_launch_gemini_per_model(
        self,
        model_case,
        tmp_path,
        monkeypatch,
        e2e_state,
        e2e_workspace,
        e2e_token,
        _launch_case_tag,
    ):
        import ucode.config_io as config_io_mod
        from ucode.agents import gemini

        _fail_on_catalog_error(model_case)
        model = model_case
        _require_binary("gemini")
        # Gemini CLI >= 0.45 rewrites forced flash model ids (e.g.
        # 'databricks-gemini-3-5-flash') to 'gemini-3.5-flash', which Unity
        # Catalog rejects. ucode caps the supported version below 0.45 and
        # offers a downgrade; skip here if the runner still has a too-new build
        # rather than asserting against a version we deliberately don't support.
        too_new = gemini.too_new_version()
        if too_new is not None:
            pytest.skip(
                f"Installed Gemini CLI {too_new} is past the supported ceiling "
                f"({gemini.MAX_GEMINI_VERSION_TEXT}); run `ucode gemini` to downgrade."
            )

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr(gemini, "GEMINI_ENV_PATH", tmp_path / "ucode.env")
        monkeypatch.setattr(gemini, "GEMINI_BACKUP_PATH", tmp_path / "gemini-ucode-env.backup")
        monkeypatch.setattr(gemini, "GEMINI_HOME_DIR", tmp_path / ".gemini-home")
        monkeypatch.setattr(
            gemini, "GEMINI_SETTINGS_PATH", tmp_path / ".gemini-home" / ".gemini" / "settings.json"
        )
        # Run from tmp_path so Gemini sees an untrusted folder — that mirrors
        # what users hit on a fresh checkout and exercises the trust + .env
        # discovery code paths.
        monkeypatch.chdir(tmp_path)

        timeout_seconds = int(os.environ.get("UCODE_E2E_AGENT_TIMEOUT", "60"))
        with pytest.MonkeyPatch().context() as mp:
            mp.setattr("ucode.state.save_state", lambda s: None)
            mp.setattr(
                "ucode.agents.gemini.get_databricks_token",
                lambda ws, profile=None, **kwargs: e2e_token,
            )
            state = {**e2e_state, "workspace": e2e_workspace}
            gemini.write_tool_config(state, model, token=e2e_token)
        # Launch the real Gemini CLI with the exact command ucode uses,
        # against the just-written config, to keep actual CLI smoke coverage
        # without bringing a validation probe back into `ucode configure`.
        env = gemini.build_runtime_env(e2e_workspace, model, e2e_token)
        _configure_gemini_minimal_thinking(gemini.GEMINI_SETTINGS_PATH)
        case_id = _launch_case_tag
        # Gemini splits custom headers at commas, so send a single JSON tag.
        tags = json.dumps({"ug_ci_case": case_id})
        env["GEMINI_CLI_CUSTOM_HEADERS"] += f",{AI_GATEWAY_REQUEST_TAGS_HEADER}:{tags}"
        try:
            result = _run_agent(gemini.validate_cmd("gemini"), env=env, timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            pytest.fail(f"model={model} timed out after {timeout_seconds}s (ug_ci_case={case_id})")
        if result.returncode != 0 or not result.stdout.strip():
            pytest.fail(
                f"Gemini launch failure: model={model} rc={result.returncode} ug_ci_case={case_id} "
                f"stdout={result.stdout[-500:]!r} stderr={result.stderr[-1500:]!r}"
            )


class TestGeminiFreshInstall:
    """Verify Gemini works from ucode env without writing user settings.json."""

    def test_does_not_write_settings_json_for_auth(
        self, tmp_path, monkeypatch, e2e_state, e2e_workspace, e2e_token
    ):
        import ucode.config_io as config_io_mod
        from ucode.agents import gemini

        settings_path = tmp_path / "settings.json"
        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr(gemini, "GEMINI_ENV_PATH", tmp_path / "ucode.env")
        monkeypatch.setattr(gemini, "GEMINI_BACKUP_PATH", tmp_path / "gemini-ucode-env.backup")

        gemini_models: list = e2e_state.get("gemini_models") or []
        model = gemini_models[0] if gemini_models else "some-model"

        with pytest.MonkeyPatch().context() as mp:
            mp.setattr("ucode.state.save_state", lambda s: None)
            gemini.write_tool_config(
                {**e2e_state, "workspace": e2e_workspace}, model, token=e2e_token
            )

        assert not settings_path.exists(), "settings.json should not be created"
        assert (tmp_path / "ucode.env").exists(), "ucode Gemini env file was not created"


class TestOpencodeLaunch:
    """Run OpenCode against the available native and OSS model providers."""

    def _all_models(self, e2e_state: dict) -> list[tuple[str, str]]:
        """Return [(provider, model_id), ...] for all opencode models."""
        opencode_models: dict = e2e_state.get("opencode_models") or {}
        out: list[tuple[str, str]] = []
        for provider, models in opencode_models.items():
            for model in models or []:
                if _model_is_skipped(model, "opencode"):
                    continue
                out.append((provider, model))
        return out

    def test_launch_opencode_per_model(
        self, model_case, tmp_path, monkeypatch, e2e_state, e2e_workspace, e2e_token
    ):
        import time

        import ucode.config_io as config_io_mod
        from ucode.agents import opencode

        _fail_on_catalog_error(model_case)
        provider, model = model_case
        _require_binary("opencode")

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        xdg = tmp_path / "opencode-xdg"
        config_path = xdg / "opencode" / "opencode.json"
        backup_path = tmp_path / "opencode-config.backup.json"
        monkeypatch.setattr(opencode, "OPENCODE_XDG_CONFIG_HOME", xdg)
        monkeypatch.setattr(opencode, "OPENCODE_CONFIG_PATH", config_path)
        monkeypatch.setattr(opencode, "OPENCODE_BACKUP_PATH", backup_path)

        with pytest.MonkeyPatch().context() as mp:
            mp.setattr("ucode.state.save_state", lambda s: None)
            mp.setattr(
                "ucode.agents.opencode.get_databricks_token",
                lambda ws, profile=None, **kwargs: e2e_token,
            )
            opencode.write_tool_config(
                {**e2e_state, "workspace": e2e_workspace},
                model,
                token=e2e_token,
            )

        _configure_opencode_minimal_thinking(config_path)
        cmd = [*opencode.validate_cmd("opencode"), "--print-logs", "--log-level", "INFO"]
        print(f"[opencode-per-model] -> {provider}/{model}", flush=True)
        t0 = time.monotonic()
        try:
            result = run_opencode(cmd, opencode.build_runtime_env(e2e_token), 180, provider, model)
        except subprocess.TimeoutExpired:
            elapsed = time.monotonic() - t0
            pytest.fail(
                f"OpenCode launch failure: provider={provider} model={model} "
                f"TIMEOUT after {elapsed:.1f}s; see OpenCode diagnostics",
                pytrace=False,
            )
        elapsed = time.monotonic() - t0
        status = "OK" if opencode_succeeded(result) else f"FAIL rc={result.returncode}"
        print(f"[opencode-per-model] {provider}/{model} {status} ({elapsed:.1f}s)", flush=True)
        if not opencode_succeeded(result):
            pytest.fail(
                f"OpenCode launch failure: provider={provider} model={model} "
                f"rc={result.returncode} elapsed={elapsed:.1f}s; see OpenCode diagnostics",
                pytrace=False,
            )

    def test_launch_deepseek_v4_pro(
        self, tmp_path, monkeypatch, e2e_state, e2e_workspace, e2e_token
    ):
        """Discover and invoke the live versioned DeepSeek V4 Pro model."""
        import ucode.config_io as config_io_mod
        from ucode.agents import opencode

        _require_binary("opencode")
        _, _, _, oss_models, reason = discover_model_services(e2e_workspace, e2e_token)
        assert reason is None, reason
        model = next((m for m in oss_models if "deepseek-v4-pro" in m), None)
        if model is None:
            pytest.skip("DeepSeek V4 Pro is not available on this workspace")

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        xdg = tmp_path / "opencode-xdg"
        monkeypatch.setattr(opencode, "OPENCODE_XDG_CONFIG_HOME", xdg)
        monkeypatch.setattr(opencode, "OPENCODE_CONFIG_PATH", xdg / "opencode" / "opencode.json")
        monkeypatch.setattr(
            opencode, "OPENCODE_BACKUP_PATH", tmp_path / "opencode-config.backup.json"
        )
        monkeypatch.setattr("ucode.state.save_state", lambda state: None)
        monkeypatch.setattr(
            "ucode.agents.opencode.get_databricks_token",
            lambda workspace, profile=None, **kwargs: e2e_token,
        )

        state = {
            **e2e_state,
            "workspace": e2e_workspace,
            "oss_models": oss_models,
            "opencode_models": {
                **(e2e_state.get("opencode_models") or {}),
                "oss": oss_models,
            },
        }
        opencode.write_tool_config(state, model, token=e2e_token)

        result = _run_agent(
            opencode.validate_cmd("opencode"),
            env=opencode.build_runtime_env(e2e_token),
            timeout=180,
        )
        combined = (result.stdout + result.stderr).strip()
        assert result.returncode == 0 and combined, (
            f"DeepSeek model={model} rc={result.returncode} "
            f"stdout={result.stdout[:300]!r} stderr={result.stderr[:500]!r}"
        )

    def test_recovers_from_rejected_initial_token(
        self, tmp_path, monkeypatch, e2e_state, e2e_workspace, e2e_token
    ):
        """Exercise the real OpenCode plugin's 401 refresh-and-retry path."""
        import ucode.config_io as config_io_mod
        from ucode.agents import opencode

        _require_binary("opencode")
        models = self._all_models(e2e_state)
        if not models:
            pytest.skip("No OpenCode models available on this workspace")

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        xdg = tmp_path / "opencode-xdg"
        monkeypatch.setattr(opencode, "OPENCODE_XDG_CONFIG_HOME", xdg)
        monkeypatch.setattr(opencode, "OPENCODE_CONFIG_PATH", xdg / "opencode" / "opencode.json")
        monkeypatch.setattr(
            opencode, "OPENCODE_BACKUP_PATH", tmp_path / "opencode-config.backup.json"
        )
        monkeypatch.setattr("ucode.state.save_state", lambda s: None)

        _, model = models[0]
        rejected_token = "ucode-intentionally-rejected-token"
        opencode.write_tool_config(
            {**e2e_state, "workspace": e2e_workspace},
            model,
            token=rejected_token,
        )
        _configure_opencode_minimal_thinking(opencode.OPENCODE_CONFIG_PATH)

        env = opencode.build_runtime_env(rejected_token)
        # CI authenticates this way; the helper subprocess inherits it and
        # returns the known-good token after OpenCode's first request gets 401.
        env["DATABRICKS_BEARER"] = e2e_token
        result = _run_agent(
            opencode.validate_cmd("opencode"),
            env=env,
            timeout=180,
        )
        combined = (result.stdout + result.stderr).strip()
        assert result.returncode == 0 and combined, (
            "OpenCode did not recover after its initial token was rejected: "
            f"rc={result.returncode} stdout={result.stdout[:300]!r} "
            f"stderr={result.stderr[:500]!r}"
        )


class TestCopilotLaunch:
    """Run Copilot on every catalog model through one session registry.

    Gemini is excluded by design — Databricks' Gemini translator rejects the
    `stream_options` field Copilot CLI sends. Other incompatible models are
    scoped to Copilot in E2E_MODEL_SKIP_HARNESSES.
    """

    def _all_models(self, e2e_state: dict) -> list[tuple[str, str]]:
        """Return [(family, model_id), ...] for every model copilot can talk to."""
        out: list[tuple[str, str]] = []
        claude_models: dict = e2e_state.get("claude_models") or {}
        for family, model_id in _launchable_model_items(claude_models):
            out.append((f"claude-{family}", model_id))
        for model in e2e_state.get("codex_models") or []:
            if _model_is_skipped(model, "copilot"):
                continue
            out.append(("codex", model))
        listed_models = e2e_state.get("copilot_listed_models", [])
        if listed_models is None:
            raise RuntimeError("Couldn't list the workspace's models.")
        for model in listed_models:
            if not _model_is_skipped(model, "copilot"):
                out.append(("listed", model))
        return out

    def test_incompatible_models_are_skipped(self):
        state = {
            "codex_models": [
                "databricks-gpt-5-6-sol",
                "databricks-gpt-5-5",
                "databricks-gpt-5-3-codex",
            ],
            "copilot_listed_models": ["system.ai.grok-4-7"],
        }
        assert self._all_models(state) == [
            ("codex", "databricks-gpt-5-6-sol"),
            ("codex", "databricks-gpt-5-5"),
            ("listed", "system.ai.grok-4-7"),
        ]

    def test_an_empty_listing_fails_only_copilot(self):
        state = {"codex_models": ["system.ai.gpt-5-5"], "copilot_listed_models": None}
        with pytest.raises(RuntimeError, match="Couldn't list"):
            _copilot_launch_models(state)
        assert _codex_launch_models(state)

    def test_launch_copilot_per_model(
        self, model_case, tmp_path, monkeypatch, e2e_state, e2e_workspace, e2e_token
    ):
        import ucode.config_io as config_io_mod
        from ucode.agents import copilot

        _fail_on_catalog_error(model_case)
        _family, model_id = model_case
        _require_binary("copilot")

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr(copilot, "COPILOT_CONFIG_DIR", tmp_path / ".copilot")
        catalog = copilot.build_copilot_catalog(
            [model_id], listed=e2e_state.get("copilot_listed_models") or []
        )
        model = catalog[0]

        from ucode import gateway_proxy

        # Copilot only ever sees the loopback proxy and a session secret; the proxy
        # forwards to the real gateway with the e2e token.
        session_secret = secrets.token_urlsafe(32)
        monkeypatch.setenv("UG_E2E_SESSION_SECRET", session_secret)
        server, cache, client = gateway_proxy.start_gateway_auth_proxy(
            e2e_workspace,
            lambda force_refresh: e2e_token,
            session_secret=session_secret,
            added_headers=copilot.proxy_headers({}),
            sign_in_hint="Check the e2e token.",
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        proxy_base_url = f"http://127.0.0.1:{server.server_address[1]}"

        config = copilot.render_providers_config(catalog, proxy_base_url, session_secret)
        try:
            with copilot.session_registry(config) as registry_path:
                env = copilot.build_runtime_env(registry_path, model)
                _require_supported_copilot(env)
                cmd = [*copilot.validate_cmd("copilot"), "--model", model.ref]
                result = _run_agent(cmd, env=env, timeout=120)
                combined = (result.stdout + result.stderr).strip()
                if result.returncode != 0 or not combined:
                    pytest.fail(
                        f"Copilot launch failure: model={model.ref} rc={result.returncode} "
                        f"stdout={result.stdout[:300]!r} stderr={result.stderr[:300]!r}"
                    )
        finally:
            cache.stop()
            server.shutdown()
            server.server_close()
            client.close()


class TestPiLaunch:
    """Run pi against every available model across all four providers.

    Pi has dedicated providers per family (claude, codex, gemini, oss); this
    test exercises each one end-to-end through the validation path.
    """

    def _all_models(self, e2e_state: dict) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        claude_models: dict = e2e_state.get("claude_models") or {}
        for family, model_id in _launchable_model_items(claude_models):
            out.append((f"claude-{family}", model_id))
        for model in e2e_state.get("codex_models") or []:
            if not _model_is_skipped(model, "pi"):
                out.append(("codex", model))
        for model in e2e_state.get("gemini_models") or []:
            if not _model_is_skipped(model, "pi"):
                out.append(("gemini", model))
        for model in e2e_state.get("oss_models") or []:
            if not _model_is_skipped(model, "pi"):
                out.append(("oss", model))
        return out

    def test_incompatible_models_are_skipped(self):
        state = {
            "codex_models": [
                "databricks-gpt-5-3-codex",
                "databricks-gpt-6-luna",
                "databricks-gpt-5-4",
            ],
            "oss_models": ["system.ai.glm-5-4"],
        }
        assert self._all_models(state) == [
            ("codex", "databricks-gpt-6-luna"),
            ("codex", "databricks-gpt-5-4"),
            ("oss", "system.ai.glm-5-4"),
        ]

    def test_launch_pi_per_model(
        self, model_case, tmp_path, monkeypatch, e2e_state, e2e_workspace, e2e_token
    ):
        import ucode.config_io as config_io_mod
        from ucode.agents import pi

        _fail_on_catalog_error(model_case)
        family, model = model_case
        _require_binary("pi")

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        # Point PI_CODING_AGENT_DIR and ucode's config writer at the same
        # isolated directory without changing the process HOME.
        pi_home = tmp_path / "pi-home"
        pi_dir = pi_home / ".pi" / "agent"
        config_path = pi_dir / "models.json"
        backup_path = tmp_path / "pi-models.backup.json"
        monkeypatch.setattr(pi, "PI_UCODE_HOME", pi_home)
        monkeypatch.setattr(pi, "PI_CONFIG_DIR", pi_dir)
        monkeypatch.setattr(pi, "PI_CONFIG_PATH", config_path)
        monkeypatch.setattr(pi, "PI_SETTINGS_PATH", pi_dir / "settings.json")
        monkeypatch.setattr(pi, "PI_SETTINGS_BACKUP_PATH", tmp_path / "pi-settings.backup.json")
        monkeypatch.setattr(pi, "PI_BACKUP_PATH", backup_path)

        with pytest.MonkeyPatch().context() as mp:
            mp.setattr("ucode.state.save_state", lambda s: None)
            mp.setattr(
                "ucode.agents.pi.get_databricks_token",
                lambda ws, profile=None, **kwargs: e2e_token,
            )
            pi.write_tool_config(
                {**e2e_state, "workspace": e2e_workspace},
                model,
                token=e2e_token,
            )

        env = pi.build_runtime_env(e2e_token)
        cmd = pi.validate_cmd("pi")
        result = _run_agent(cmd, env=env, timeout=120, pi_case=(family, model))
        combined = (result.stdout + result.stderr).strip()
        if result.returncode != 0 or not combined:
            pytest.fail(
                f"Pi launch failure: family={family} model={model} rc={result.returncode} "
                f"stdout={result.stdout[:300]!r} stderr={result.stderr[:300]!r}"
            )

    def test_ug_headers_reach_the_wire_with_their_literal_values(self, tmp_path, monkeypatch):
        """The installed Pi sends each `UG_HEADERS` header through ug's launch extension.

        Pi runs a header value starting with `!` and expands `$NAME` in one; these must arrive
        as written. A local capture server stands in for the gateway, so no workspace is needed.
        """
        import ucode.config_io as config_io_mod
        from tests.test_e2e_user_agent import (
            _CaptureServer,
            _header,
            _no_request_msg,
            _run_until_first_request,
        )
        from ucode.agents import pi

        _require_binary("pi")
        installed = pi.parse_version(pi.agent_version("pi"))
        if installed is not None and installed < pi.UG_HEADERS_VERSION:
            pytest.skip("the installed Pi predates launch headers (0.80.4)")
        pi_dir = tmp_path / "pi-home" / ".pi" / "agent"
        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr(pi, "PI_CONFIG_DIR", pi_dir)
        monkeypatch.setattr(pi, "PI_CONFIG_PATH", pi_dir / "models.json")
        monkeypatch.setattr(pi, "PI_SETTINGS_PATH", pi_dir / "settings.json")
        monkeypatch.setattr(pi, "PI_SETTINGS_BACKUP_PATH", tmp_path / "pi-settings.backup.json")
        monkeypatch.setattr(pi, "PI_BACKUP_PATH", tmp_path / "pi-models.backup.json")
        monkeypatch.setattr(
            pi, "PI_LAUNCH_HEADERS_EXTENSION_PATH", tmp_path / "pi-home" / "ug-launch-headers.js"
        )
        monkeypatch.setattr(pi, "save_state", lambda _state: None)
        monkeypatch.setenv(
            "UG_HEADERS",
            "x-databricks-traffic-id: testenv://liteswap/a\nX-Odd: !exit 1 $HOME\n"
            "user-agent: other",
        )
        server = _CaptureServer()
        server.start()
        try:
            url = f"{server.base_url}/ai-gateway/anthropic"
            state = {
                "workspace": server.base_url,
                "claude_models": {"sonnet": "test-claude-model"},
                "base_urls": {"pi": {"claude": url, "openai": url, "gemini": url}},
            }
            _, *prompt = pi.validate_cmd("pi")
            launch_headers = pi._launch_headers(prompt)
            assert launch_headers.args, (
                "ug couldn't read the installed Pi's version, so it sent no headers"
            )
            pi.write_tool_config(state, "test-claude-model", token="test-token")
            # The static bearer gives Pi's `ug auth-token` apiKey command something to print.
            env = {
                **pi.build_runtime_env("test-token"),
                **launch_headers.env,
                "DATABRICKS_BEARER": "t",
            }
            # Windows can't start the npm `pi.cmd` shim by its bare name.
            result = _run_until_first_request(
                subprocess_cross_os.resolve_command(["pi", *launch_headers.args, *prompt]),
                env,
                server,
                "/ai-gateway/anthropic",
            )
            request = server.first_request_with_path_prefix("/ai-gateway/anthropic")
        finally:
            server.stop()

        assert request is not None, _no_request_msg(server, result)
        assert _header(request, "x-databricks-traffic-id") == "testenv://liteswap/a"
        assert _header(request, "X-Odd") == "!exit 1 $HOME"
        assert (_header(request, "User-Agent") or "").startswith("ucode/")


# ---------------------------------------------------------------------------
# Web search MCP — Databricks-backed Responses API
# ---------------------------------------------------------------------------
#
# Verifies the web_search MCP path against a real workspace:
#   1. The Responses API call with tools=[{type: web_search}] returns text.
#   2. The MCP server subprocess answers initialize/tools/list and tools/call
#      correctly when DATABRICKS_HOST and UCODE_WEB_SEARCH_MODEL are set.
#
# Skipped when the workspace has no Responses-API endpoint (codex_models
# empty), since web_search is unavailable in that case by design.
# ---------------------------------------------------------------------------


def _first_codex_model(e2e_state: dict) -> str:
    models = [
        model
        for model in (e2e_state.get("codex_models") or [])
        if not _model_is_skipped(model, "web_search")
    ]
    if not models:
        pytest.skip("No Responses-API (codex) models available on this workspace")
    return models[0]


def test_web_search_supports_astra():
    state = {"codex_models": ["databricks-gpt-6-astra", "databricks-gpt-5-4"]}
    assert _first_codex_model(state) == "databricks-gpt-6-astra"


class TestWebSearchResponsesApi:
    """Hit the real Databricks Codex (Responses API) endpoint with native
    web_search and assert the model returns non-empty text."""

    def test_call_responses_api_returns_text(self, monkeypatch, e2e_state, e2e_workspace):
        from ucode import mcp_web_search

        model = _first_codex_model(e2e_state)
        monkeypatch.setenv("DATABRICKS_HOST", e2e_workspace)
        monkeypatch.setenv("UCODE_WEB_SEARCH_MODEL", model)

        payload = mcp_web_search._call_responses_api(
            "What is today's date? Use web search to confirm."
        )
        assert isinstance(payload, dict)
        text = mcp_web_search._extract_response_text(payload)
        assert text, (
            f"Responses API returned no text output. Full payload (truncated): {str(payload)[:500]}"
        )


class TestWebSearchMcpSubprocess:
    """Drive the `ucode mcp web-search` subprocess over stdio and assert the
    full MCP protocol works end-to-end with a real workspace."""

    def test_subprocess_initialize_list_and_call(self, e2e_state, e2e_workspace):
        if not shutil.which("ucode"):
            pytest.skip("`ucode` binary is not on PATH")
        model = _first_codex_model(e2e_state)

        env = {
            **os.environ,
            "DATABRICKS_HOST": e2e_workspace,
            "UCODE_WEB_SEARCH_MODEL": model,
        }
        # Three MCP requests, one per line.
        requests = [
            '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
            '{"jsonrpc":"2.0","id":2,"method":"tools/list"}',
            (
                '{"jsonrpc":"2.0","id":3,"method":"tools/call",'
                '"params":{"name":"web_search","arguments":'
                '{"query":"latest anthropic announcement"}}}'
            ),
        ]
        proc = subprocess_cross_os.run(
            ["ucode", "mcp", "web-search"],
            input="\n".join(requests) + "\n",
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
        )
        assert proc.returncode == 0, (
            f"ucode mcp web-search exited {proc.returncode}; stderr={proc.stderr[:500]!r}"
        )

        import json as _json

        responses = [_json.loads(line) for line in proc.stdout.strip().splitlines()]
        assert len(responses) == 3, f"Expected 3 responses, got {len(responses)}: {responses}"

        init = responses[0]["result"]
        assert init["serverInfo"]["name"] == "ucode-web-search"

        tools = responses[1]["result"]["tools"]
        assert any(t["name"] == "web_search" for t in tools)

        call_result = responses[2]["result"]
        assert "isError" not in call_result, (
            f"web_search tool call returned an error: {call_result['content'][0]['text'][:300]}"
        )
        text = call_result["content"][0]["text"]
        assert isinstance(text, str) and text.strip(), "tool call returned empty text"


# ---------------------------------------------------------------------------
# Auth recovery tests
# ---------------------------------------------------------------------------
#
# These tests verify that when Databricks auth fails (empty token), the agents
# recover by re-authenticating rather than hanging or crashing.
#
# Claude uses apiKeyHelper (shell command called by Claude Code on each refresh).
# Gemini/OpenCode/Copilot use get_databricks_token() at launch and on refresh.
# ---------------------------------------------------------------------------


def _make_reauth_fake_databricks(tmp_path, real_token: str) -> str:
    """Write a fake `databricks` binary that returns empty on the first `auth token`
    call, then returns a real token on subsequent calls (simulating session expiry
    followed by successful re-auth). Returns the directory containing the binary."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    call_count = tmp_path / "db_calls"
    call_count.write_text("0")
    script = tmp_path / "fake_databricks.py"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        f"calls = Path({str(call_count)!r})\n"
        "count = int(calls.read_text())\n"
        "calls.write_text(str(count + 1))\n"
        # auth login is a silent no-op (re-auth succeeds immediately)
        "if 'auth login' in ' '.join(sys.argv[1:]):\n"
        "    sys.exit(0)\n"
        # first auth token call returns empty (simulates expired session)
        f"token = '' if count == 0 else {real_token!r}\n"
        "print(json.dumps({'access_token': token, 'token_type': 'Bearer'}))\n"
    )
    # Windows finds the `.cmd` shim through PATHEXT; POSIX needs an executable `databricks`.
    if os.name == "nt":
        (tmp_path / "databricks.cmd").write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        fake = tmp_path / "databricks"
        fake.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        fake.chmod(0o755)
    return str(tmp_path)


class TestGeminiAuthRecovery:
    """Gemini uses get_databricks_token() at launch — verify it reauths and
    recovers when the first token fetch returns empty."""

    def test_recovers_when_initial_token_empty(
        self, tmp_path, monkeypatch, e2e_state, e2e_workspace, e2e_token
    ):
        import ucode.config_io as config_io_mod
        from ucode.agents import gemini

        _require_binary("gemini")
        gemini_models: list = e2e_state.get("gemini_models") or []
        if not gemini_models:
            pytest.skip("No Gemini models available on this workspace")

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr(gemini, "GEMINI_ENV_PATH", tmp_path / "ucode.env")
        monkeypatch.setattr(gemini, "GEMINI_BACKUP_PATH", tmp_path / "gemini-ucode-env.backup")
        monkeypatch.setattr(gemini, "GEMINI_HOME_DIR", tmp_path / ".gemini-home")
        monkeypatch.setattr(
            gemini, "GEMINI_SETTINGS_PATH", tmp_path / ".gemini-home" / ".gemini" / "settings.json"
        )

        model = gemini_models[0]
        fake_db_dir = _make_reauth_fake_databricks(tmp_path / "fake_db", e2e_token)

        with pytest.MonkeyPatch().context() as mp:
            mp.setattr("ucode.state.save_state", lambda s: None)
            mp.setenv("PATH", f"{fake_db_dir}{os.pathsep}{os.environ['PATH']}")
            # get_databricks_token will fail first, reauth, then return e2e_token
            _, recovered_token = gemini.write_tool_config(
                {**e2e_state, "workspace": e2e_workspace}, model
            )

        assert recovered_token == e2e_token, (
            "Expected recovered token after reauth, got empty. "
            "get_databricks_token may not be retrying after auth login."
        )

        assert _run_gemini_gateway_smoke(e2e_workspace, model, recovered_token).strip()
