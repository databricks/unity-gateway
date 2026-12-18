"""CUJ 11: opt-in CodingAgentConfig applies only under --force-agent-config (dedicated workspace)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import tomllib
from contextlib import contextmanager
from pathlib import Path

import pytest
from databricks.sdk.errors import DatabricksError

from tests.integration.utils.evidence import (
    FileTask,
    assert_completed_task_model,
    completed_task_models,
    fresh_id,
)

from .base import BaseCujTest, bearer
from .helpers.constants import (
    CLAUDE,
    CLAUDE_HAIKU_MODEL,
    CLAUDE_SONNET_MODEL,
    CODEX,
    CODEX_LUNA_MODEL,
    CODEX_SOL_MODEL,
    MANAGED_PATHS,
    NATIVE_MODEL_ALIASES,
    WORKSPACE_POLICY_PATH,
    CodingAgent,
)
from .helpers.evidence import (
    assert_claude_headless_model,
    assert_inference_evidence,
    canonical_model,
    claude_file_task,
)
from .helpers.session import (
    MACHINE_WIDE_LEAK,
    UserSession,
    dirty_runner_message,
    record_machine_wide_leak,
)
from .helpers.tui_request_recorder import TuiRequestRecorder
from .helpers.workspace import Workspace, scrubbed_api_error

CUJ_NAME = "CUJ 11 · Opt-in agent config"

pytestmark = [pytest.mark.managed, pytest.mark.workspace_isolated]

WORKSPACE_URL = "https://dbc-0d98eafc-5fdb.cloud.databricks.com"

CONFIGS_PATH = "/api/ai-gateway/v2/coding-agent-configs"
# The workspace's single opt_in_only CodingAgentConfig must publish these exact values.
OPT_IN_CLAUDE_MODELS = [CLAUDE_HAIKU_MODEL, CLAUDE_SONNET_MODEL]
OPT_IN_CLAUDE_DEFAULT_MODEL = CLAUDE_HAIKU_MODEL
OPT_IN_CODEX_MODELS = [CODEX_SOL_MODEL, CODEX_LUNA_MODEL]
OPT_IN_CODEX_DEFAULT_MODEL = CODEX_SOL_MODEL

RECEIPT_PREFIX = "Coding agent config: "
NO_CONFIG_NOTICE = "No managed coding agent config found; using your own settings"

AGENTS_STATE_PATH = Path("/etc/unitygateway/agents-state.json")
CLAUDE_MANAGED_SETTINGS_PATH = Path("/etc/claude-code/managed-settings.json")
CODEX_CONFIG_PATH = Path("/etc/codex/config.toml")
CODEX_CATALOG_PATH = Path("/etc/codex/ug-model-catalog.json")
CLAUDE_MANAGED_PLUGINS_DIR = Path("/etc/claude-code/ucode-plugins")
MACHINE_FILES = tuple(
    dict.fromkeys(
        (
            WORKSPACE_POLICY_PATH,
            AGENTS_STATE_PATH,
            CLAUDE_MANAGED_SETTINGS_PATH,
            CODEX_CONFIG_PATH,
            CODEX_CATALOG_PATH,
            *MANAGED_PATHS,
        )
    )
)


def _list_configs(client, *, include_opt_in: bool) -> list[dict]:
    query = {"include_opt_in": "true"} if include_opt_in else None
    try:
        result = client.api_client.do("GET", CONFIGS_PATH, query=query)
    except DatabricksError as error:
        raise scrubbed_api_error(error) from None
    assert not result.get("next_page_token"), "Coding agent config listing paginated"
    return result.get("coding_agent_configs", [])


def _model_list(agent_config: dict) -> list[str]:
    models = agent_config.get("models") or {}
    return list(models.get("model_services") or models.get("sources") or [])


def _validate_opt_in_config(config: dict) -> None:
    """Fail with the mismatching field when the published config differs from the constants."""
    assert config.get("opt_in_only") is True, "CUJ11 config must set opt_in_only: true"
    assert config.get("default_agent") == CodingAgent.CLAUDE_CODE, config.get("default_agent")
    agents = Workspace.agent_configs(config)
    assert set(agents) == {CodingAgent.CLAUDE_CODE, CodingAgent.CODEX}, sorted(agents)
    claude = agents[CodingAgent.CLAUDE_CODE]
    codex = agents[CodingAgent.CODEX]
    assert _model_list(claude) == OPT_IN_CLAUDE_MODELS, _model_list(claude)
    assert (claude.get("default_models") or {}).get("default_model") == (
        OPT_IN_CLAUDE_DEFAULT_MODEL
    ), claude.get("default_models")
    assert _model_list(codex) == OPT_IN_CODEX_MODELS, _model_list(codex)
    assert (codex.get("default_models") or {}).get("default_model") == (
        OPT_IN_CODEX_DEFAULT_MODEL
    ), codex.get("default_models")


def _existing_machine_files() -> list[str]:
    return [str(path) for path in (*MACHINE_FILES, CLAUDE_MANAGED_PLUGINS_DIR) if path.exists()]


def _headless_models(result) -> set[str]:
    """Models from the final Claude JSON result's modelUsage, using the native-alias map."""
    final = None
    for line in result.stdout.splitlines():
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and payload.get("type") == "result":
            final = payload
    assert final is not None and not final.get("is_error"), result.stdout
    usage = final.get("modelUsage") or {}
    assert usage, result.stdout
    return {NATIVE_MODEL_ALIASES.get(model, model) for model in map(canonical_model, usage)}


def _output(result) -> str:
    return result.stdout + result.stderr


def _user_cache_config(session: UserSession) -> dict:
    path = session.home / ".ucode" / "managed-config.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8")).get("config") or {}


@contextmanager
def _env(session: UserSession, **updates: str):
    previous = {key: session.env.get(key) for key in updates}
    session.env.update(updates)
    try:
        yield
    finally:
        for key, old in previous.items():
            if old is None:
                session.env.pop(key, None)
            else:
                session.env[key] = old


class TestCujOptInConfig(BaseCujTest):
    WORKSPACE_URL = WORKSPACE_URL

    @pytest.fixture(scope="class")
    @classmethod
    def cuj(cls, request, tmp_path_factory):
        """Same guards and teardown as conftest's `cuj`, reading the opt-in config with include_opt_in.

        conftest's fixture requires exactly one default-listed config, which this workspace
        never returns, so it cannot set up this CUJ.
        """
        assert os.name == "posix", "Full TUI CUJs require a disposable POSIX runner"
        assert not WORKSPACE_POLICY_PATH.exists(), (
            f"Existing workspace policy {WORKSPACE_POLICY_PATH}; use a clean disposable runner."
        )
        assert not any(path.exists() for path in MACHINE_FILES), dirty_runner_message(
            request.config.stash.get(MACHINE_WIDE_LEAK, None)
        )
        for tool in ("ug", CLAUDE, CODEX, "databricks"):
            assert shutil.which(tool), f"Install the required CLI before running this CUJ: {tool}"

        class_bearer = bearer(cls.workspace)
        run_directory = tmp_path_factory.mktemp(cls.__name__)
        artifacts = run_directory / "artifacts"
        print(f"CUJ artifacts: {artifacts}")
        with tempfile.TemporaryDirectory(prefix="ug-cuj-", dir="/tmp") as temporary:
            workspace = Workspace(cls.workspace)
            recorder = TuiRequestRecorder(workspace.url)
            ug = shutil.which("ug")
            assert ug, "Install ug before running this CUJ."
            session = UserSession(Path(temporary), Path(ug), artifacts, class_bearer)
            failure = None
            try:
                with recorder:
                    try:
                        configs = _list_configs(workspace.client, include_opt_in=True)
                        assert len(configs) == 1, (
                            f"Expected one opt-in config, found {len(configs)}"
                        )
                        published = Workspace.policy(configs[0])
                        try:
                            yield session, workspace, recorder
                        finally:
                            try:
                                current = _list_configs(workspace.client, include_opt_in=True)
                                assert [Workspace.policy(config) for config in current] == [
                                    published
                                ], "Published workspace configuration changed during the CUJ"
                            finally:
                                try:
                                    session.revert_machine_wide(
                                        "cleanup-revert",
                                        "CUJ11 teardown left machine-wide agent settings",
                                    )
                                finally:
                                    record_machine_wide_leak(request)
                    except DatabricksError as error:
                        raise scrubbed_api_error(error) from None
            except BaseException as error:
                failure = error
                raise
            finally:
                recorder.record_evidence(session, failure)

    @pytest.fixture(scope="class")
    @classmethod
    def admin_install(cls, cuj):
        """Install ug outside /home so `ug configure --global` accepts it; revert on teardown."""
        session, _, _ = cuj
        sudo = shutil.which("sudo")
        uv = shutil.which("uv")
        assert sudo, "CUJ11 --global checks need sudo."
        assert uv, "CUJ11 --global checks need uv on PATH."
        repo_root = Path(__file__).resolve().parents[2]
        root = Path("/opt") / f"ug-cuj11-{fresh_id()}"
        subprocess.run(
            [sudo, "-n", "install", "-d", "-m", "0755", "-o", str(os.getuid()), str(root)],
            check=True,
            timeout=30,
        )
        original_binary = session.binary
        original_path = session.env.get("PATH", "")
        try:
            keep = (
                "PATH",
                "HOME",
                "LANG",
                "LC_ALL",
                "UV_INDEX_URL",
                "UV_HTTP_TIMEOUT",
                "UV_HTTP_RETRIES",
                "UV_CACHE_DIR",
                "SSL_CERT_FILE",
                "SSL_CERT_DIR",
                "REQUESTS_CA_BUNDLE",
                "HTTPS_PROXY",
                "HTTP_PROXY",
                "NO_PROXY",
            )
            env = {key: os.environ[key] for key in keep if key in os.environ}
            env.update(
                {
                    "UV_TOOL_DIR": str(root / "tools"),
                    "UV_TOOL_BIN_DIR": str(root / "bin"),
                    "UV_PYTHON_INSTALL_DIR": str(root / "python"),
                }
            )
            subprocess.run(
                [
                    uv,
                    "tool",
                    "install",
                    "--force",
                    "--python-preference",
                    "only-managed",
                    str(repo_root),
                ],
                env=env,
                check=True,
                timeout=300,
            )
            binary = root / "bin" / "ug"
            assert binary.is_file(), f"Missing shared ug binary at {binary}"
            session.binary = binary
            session.env["PATH"] = os.pathsep.join([str(binary.parent), original_path])
            try:
                yield binary
            finally:
                try:
                    if AGENTS_STATE_PATH.exists() or WORKSPACE_POLICY_PATH.exists():
                        session.run("-n", str(binary), "revert", binary=Path(sudo), ok=False)
                    leftovers = _existing_machine_files()
                    if leftovers:
                        session.run("-n", "rm", "-rf", *leftovers, binary=Path(sudo), ok=False)
                    assert not _existing_machine_files(), "CUJ11 cleanup left machine files"
                finally:
                    session.binary = original_binary
                    session.env["PATH"] = original_path
        finally:
            subprocess.run([sudo, "-n", "rm", "-rf", str(root)], check=False, timeout=60)

    def _claude_turn(self, session, recorder, task, *flags: str):
        checkpoint = recorder.checkpoint()
        # Only the admin --global run loaded the config, so the user may have no refresh record.
        if (session.home / ".ucode" / "refresh_ts.json").exists():
            recorder.prepare_launch()
        result = session.run(
            CLAUDE,
            *flags,
            "-p",
            task.prompt,
            "--output-format",
            "json",
            "--allowedTools",
            "Read",
            timeout=240,
        )
        task.assert_headless_answer(CLAUDE, result)
        return result, checkpoint

    def _codex_turn(self, session, recorder, task, *flags: str):
        checkpoint = recorder.checkpoint()
        recorder.prepare_launch()
        result = session.run(
            CODEX,
            *flags,
            "--",
            "exec",
            "--skip-git-repo-check",
            "--json",
            task.prompt,
            timeout=240,
        )
        task.assert_headless_answer(CODEX, result)
        return result, checkpoint

    def test_default_listing_hides_the_opt_in_config(self, cuj):
        _, workspace, _ = cuj
        configs = _list_configs(workspace.client, include_opt_in=False)
        assert not [config for config in configs if config.get("opt_in_only")], configs

    def test_forced_listing_publishes_exactly_the_opt_in_config(self, cuj):
        _, workspace, _ = cuj
        configs = _list_configs(workspace.client, include_opt_in=True)
        assert len(configs) == 1, f"Expected one opt-in config, found {len(configs)}"
        _validate_opt_in_config(Workspace.policy(configs[0]))

    def test_unforced_user_configure_and_claude_launch_ignore_opt_in_config(self, cuj):
        session, _, recorder = cuj
        # No default-listed config: unforced configure without --agents opens the interactive
        # agent picker, which aborts on a non-terminal stdin.
        recorder.configure_session(
            session,
            [
                "configure",
                "--user",
                "--agents",
                "claude,codex",
                "--skip-upgrade",
                "--disable-databricks-ai-tools",
            ],
        )
        assert not _existing_machine_files(), _existing_machine_files()
        assert not _user_cache_config(session), "Unforced configure cached an opt-in config"

        task = claude_file_task(session)
        result, _ = self._claude_turn(session, recorder, task)
        assert NO_CONFIG_NOTICE in _output(result), _output(result)
        assert RECEIPT_PREFIX not in _output(result), _output(result)
        assert OPT_IN_CLAUDE_DEFAULT_MODEL not in _headless_models(result), _headless_models(result)
        assert not _existing_machine_files(), _existing_machine_files()
        settings = session.home / ".claude" / "ucode-settings.json"
        if settings.is_file():
            env = json.loads(settings.read_text(encoding="utf-8")).get("env") or {}
            assert canonical_model(env.get("ANTHROPIC_MODEL", "")) != canonical_model(
                OPT_IN_CLAUDE_DEFAULT_MODEL
            ), env

    def test_unforced_codex_launch_ignores_opt_in_config(self, cuj):
        session, _, recorder = cuj
        task = FileTask(session)
        result, _ = self._codex_turn(session, recorder, task)
        assert NO_CONFIG_NOTICE in _output(result), _output(result)
        assert RECEIPT_PREFIX not in _output(result), _output(result)
        observed = {
            canonical_model(model) for model in completed_task_models(session, CODEX, task.value)
        }
        assert observed, "No completed Codex task model evidence"
        assert canonical_model(OPT_IN_CODEX_DEFAULT_MODEL) not in observed, observed
        assert not _existing_machine_files(), _existing_machine_files()

    def test_forced_claude_launch_applies_config_to_this_run_only(self, cuj):
        session, _, recorder = cuj
        task = claude_file_task(session)
        result, checkpoint = self._claude_turn(session, recorder, task, "--force-agent-config")
        assert RECEIPT_PREFIX in _output(result), _output(result)
        assert NO_CONFIG_NOTICE not in _output(result), _output(result)
        assert_claude_headless_model(result, OPT_IN_CLAUDE_DEFAULT_MODEL)
        assert_inference_evidence(recorder, checkpoint, CLAUDE, task, OPT_IN_CLAUDE_DEFAULT_MODEL)
        assert not _existing_machine_files(), _existing_machine_files()

    def test_forced_codex_launch_applies_config_to_this_run_only(self, cuj):
        session, _, recorder = cuj
        task = FileTask(session)
        result, checkpoint = self._codex_turn(session, recorder, task, "--force-agent-config")
        assert RECEIPT_PREFIX in _output(result), _output(result)
        assert NO_CONFIG_NOTICE not in _output(result), _output(result)
        assert_completed_task_model(session, CODEX, task.value, OPT_IN_CODEX_DEFAULT_MODEL)
        assert_inference_evidence(recorder, checkpoint, CODEX, task, OPT_IN_CODEX_DEFAULT_MODEL)
        assert not _existing_machine_files(), _existing_machine_files()

    def test_env_var_forces_the_same_run(self, cuj):
        session, _, recorder = cuj
        task = claude_file_task(session)
        with _env(session, UG_FORCE_AGENT_CONFIG="1"):
            result, checkpoint = self._claude_turn(session, recorder, task)
        assert RECEIPT_PREFIX in _output(result), _output(result)
        assert_claude_headless_model(result, OPT_IN_CLAUDE_DEFAULT_MODEL)
        assert_inference_evidence(recorder, checkpoint, CLAUDE, task, OPT_IN_CLAUDE_DEFAULT_MODEL)

    def test_dropping_the_flag_rolls_back_in_the_same_session(self, cuj):
        session, _, recorder = cuj
        task = claude_file_task(session)
        result, _ = self._claude_turn(session, recorder, task)
        assert NO_CONFIG_NOTICE in _output(result), _output(result)
        assert RECEIPT_PREFIX not in _output(result), _output(result)
        assert OPT_IN_CLAUDE_DEFAULT_MODEL not in _headless_models(result), _headless_models(result)
        assert not _user_cache_config(session).get("opt_in_only"), "Opt-in config was replayed"

    def test_forced_global_configure_installs_machine_files(self, cuj, admin_install):
        session, _, recorder = cuj
        session.run(
            "configure",
            "--global",
            "--force-agent-config",
            "--workspace",
            recorder.url,
            "--skip-upgrade",
            "--disable-databricks-ai-tools",
            timeout=240,
        )
        policy = json.loads(WORKSPACE_POLICY_PATH.read_text(encoding="utf-8"))
        _validate_opt_in_config(policy["config"])
        claude_env = (
            json.loads(CLAUDE_MANAGED_SETTINGS_PATH.read_text(encoding="utf-8")).get("env") or {}
        )
        # The managed run pins the config's models as family defaults; ANTHROPIC_MODEL stays
        # launch-only (published_agent_config.claude_ug_values pops it).
        assert canonical_model(claude_env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL", "")) == (
            canonical_model(OPT_IN_CLAUDE_DEFAULT_MODEL)
        ), claude_env
        assert canonical_model(claude_env.get("ANTHROPIC_DEFAULT_SONNET_MODEL", "")) == (
            canonical_model(CLAUDE_SONNET_MODEL)
        ), claude_env
        assert "ANTHROPIC_MODEL" not in claude_env, claude_env
        codex = tomllib.loads(CODEX_CONFIG_PATH.read_text(encoding="utf-8"))
        assert canonical_model(codex.get("model", "")) == canonical_model(
            OPT_IN_CODEX_DEFAULT_MODEL
        ), codex

    def test_unforced_launch_after_admin_install_still_applies_machine_config(
        self, cuj, admin_install
    ):
        session, _, recorder = cuj
        task = claude_file_task(session)
        result, checkpoint = self._claude_turn(session, recorder, task)
        assert RECEIPT_PREFIX in _output(result), _output(result)
        assert NO_CONFIG_NOTICE not in _output(result), _output(result)
        assert_claude_headless_model(result, OPT_IN_CLAUDE_DEFAULT_MODEL)
        assert_inference_evidence(recorder, checkpoint, CLAUDE, task, OPT_IN_CLAUDE_DEFAULT_MODEL)
