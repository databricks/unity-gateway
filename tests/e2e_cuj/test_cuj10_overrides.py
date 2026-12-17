"""Live E2E checks for CodingAgentConfig user and group overrides (one workspace, two SPs)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from databricks.sdk import WorkspaceClient
from databricks.sdk.errors import DatabricksError, PermissionDenied

from tests.integration.utils.evidence import FileTask, assert_completed_task_model, fresh_id

from .base import BaseCujTest, bearer, make_workspace_client
from .helpers.constants import (
    CLAUDE,
    CODEX,
    INFERENCE_PATHS,
    MANAGED_PATHS,
    WORKSPACE_POLICY_PATH,
    CodingAgent,
)
from .helpers.evidence import (
    assert_claude_headless_model,
    assert_inference_evidence,
    claude_file_task,
)
from .helpers.session import UserSession
from .helpers.workspace import Workspace

CUJ_NAME = "CUJ 10 · Config overrides"

pytestmark = [pytest.mark.managed, pytest.mark.workspace_isolated]

WORKSPACE_URL = "https://dbc-02932cb9-3883.cloud.databricks.com"

ADMIN_CLIENT_ID_ENV = "MDM_E2E_PROVISION_CLIENT_ID"
ADMIN_CLIENT_SECRET_ENV = "MDM_E2E_PROVISION_CLIENT_SECRET"
DEV_CLIENT_ID_ENV = "MDM_E2E_CALLER_CLIENT_ID"
DEV_CLIENT_SECRET_ENV = "MDM_E2E_CALLER_CLIENT_SECRET"

CONFIGS_PATH = "/api/ai-gateway/v2/coding-agent-configs"
RESOLVE_PATH = f"{CONFIGS_PATH}:resolveCodingAgentConfig"
SCIM_ME_PATH = "/api/2.0/preview/scim/v2/Me"

PARENT_GROUP = "ug-e2e-parent-group"
CHILD_GROUP = "ug-e2e-child-group"
OTHER_GROUP = "ug-e2e-other-group"
PHANTOM_PRINCIPAL = "ug-e2e-phantom@example.com"
UNMATCHED_PRINCIPAL = "ug-e2e-nobody@example.com"

CLAUDE_MANAGED_SETTINGS_PATH = Path("/etc/claude-code/managed-settings.json")
CLAUDE_MANAGED_PLUGINS_DIR = Path("/etc/claude-code/ucode-plugins")
CODEX_REQUIREMENTS_PATH = Path("/etc/codex/requirements.toml")
CODEX_CONFIG_PATH = Path("/etc/codex/config.toml")
CODEX_CATALOG_PATH = Path("/etc/codex/ug-model-catalog.json")
AGENTS_STATE_PATH = Path("/etc/unitygateway/agents-state.json")

EXIT_USAGE = 2
EXIT_FETCH = 4


@dataclass(frozen=True)
class PrincipalIdentity:
    client_id: str
    numeric_id: str
    user_name: str


@dataclass(frozen=True)
class FixtureContract:
    published: dict[str, Any]
    base_claude_models: list[str]
    base_claude_default: str
    base_claude_sonnet: str
    base_codex_default: str
    sp2_opus_default: str
    child_claude_models: list[str]
    child_claude_default: str
    other_codex_default: str
    admin: PrincipalIdentity
    dev: PrincipalIdentity


def _scrubbed(error: DatabricksError) -> RuntimeError:
    return RuntimeError(f"Workspace API failed: {type(error).__name__}")


def _scim_identity(client: WorkspaceClient, client_id_env: str) -> PrincipalIdentity:
    client_id = os.environ.get(client_id_env, "").strip()
    assert client_id, f"Set {client_id_env}."
    try:
        me = client.api_client.do("GET", SCIM_ME_PATH)
    except DatabricksError as error:
        raise _scrubbed(error) from None
    assert isinstance(me, dict), me
    numeric_id = str(me.get("id") or "").strip()
    user_name = str(me.get("userName") or me.get("applicationId") or client_id).strip()
    assert numeric_id, f"SCIM Me returned no numeric id for {client_id_env}"
    return PrincipalIdentity(client_id=client_id, numeric_id=numeric_id, user_name=user_name)


def _agent_map(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return Workspace.agent_configs(config)


def _model_list(agent_config: dict[str, Any]) -> list[str]:
    models = agent_config.get("models") or {}
    return list(models.get("model_services") or models.get("sources") or [])


def _lower_headers(headers: dict[str, str] | None) -> dict[str, str]:
    return {key.lower(): value for key, value in (headers or {}).items()}


def _parse_anthropic_custom_headers(raw: str | None) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in (raw or "").splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            parsed[key.strip().lower()] = value.strip()
    return parsed


def _find_override_index(overrides: list[dict[str, Any]], principal: str) -> int:
    target = principal.strip().lower()
    for index, entry in enumerate(overrides):
        principals = {p.strip().lower() for p in entry.get("principals") or []}
        if target in principals:
            return index
    raise AssertionError(f"Expected override matching principal {principal!r} in published config")


def _validate_fixture(
    published: dict[str, Any],
    admin: PrincipalIdentity,
    dev: PrincipalIdentity,
) -> FixtureContract:
    """Validate the static read-only 5-override fixture contract without mutating the workspace."""
    assert published.get("default_agent") == CodingAgent.CLAUDE_CODE, (
        "CUJ10 base config must set default_agent=CODING_AGENT_CLAUDE_CODE"
    )
    base_agents = _agent_map(published)
    assert CodingAgent.CLAUDE_CODE in base_agents, "CUJ10 base config must enable Claude Code"
    assert CodingAgent.CODEX in base_agents, (
        "CUJ10 base config must enable Codex (shared with MDM E2E base smoke turns)"
    )
    assert CodingAgent.GITHUB_COPILOT not in base_agents, (
        "CUJ10 base config must omit Copilot so parent-group override proves agent append"
    )

    base_claude = base_agents[CodingAgent.CLAUDE_CODE]
    base_codex = base_agents[CodingAgent.CODEX]
    base_claude_models = _model_list(base_claude)
    assert len(base_claude_models) >= 2, "CUJ10 base Claude must list at least 2 models"
    base_claude_defaults = base_claude.get("default_models") or {}
    base_claude_default = base_claude_defaults.get("default_model")
    base_claude_sonnet = base_claude_defaults.get("default_sonnet_model")
    assert base_claude_default and base_claude_sonnet, (
        "CUJ10 base Claude must set default_model and default_sonnet_model"
    )
    assert (base_claude.get("tracing") or {}).get("enabled") is not True, (
        "CUJ10 base Claude must have tracing disabled"
    )
    base_claude_headers = _lower_headers(base_claude.get("http_headers"))
    assert base_claude_headers.get("x-ug-base") == "base", base_claude_headers
    assert base_claude_headers.get("x-ug-order") == "base", base_claude_headers

    base_native = (
        (base_claude.get("agent_native_config") or {})
        .get("claude_code", {})
        .get("managed_settings", {})
    )
    assert base_native.get("cleanupPeriodDays") == 14, base_native
    base_env = base_native.get("env") or {}
    assert base_env.get("UG_E2E_BASE_KEEP") == "keep", base_native
    assert base_env.get("UG_E2E_MERGE_KEY") == "base", base_native
    assert base_env.get("UG_E2E_DROP_ME") == "gone", base_native

    base_codex_default = (base_codex.get("default_models") or {}).get("default_model")
    assert base_codex_default, "CUJ10 base Codex must set default_model"
    assert _lower_headers(base_codex.get("http_headers")).get("x-ug-base") == "base"

    overrides = published.get("overrides") or []
    assert len(overrides) >= 5, f"CUJ10 requires 5 ordered overrides; found {len(overrides)}"

    sp2_aliases = {
        dev.client_id.lower(),
        dev.user_name.lower(),
        dev.numeric_id.lower(),
    }
    idx_sp2 = next(
        (
            i
            for i, entry in enumerate(overrides)
            if sp2_aliases & {p.strip().lower() for p in entry.get("principals") or []}
        ),
        None,
    )
    assert idx_sp2 is not None, (
        f"CUJ10 requires an override matching SP2 ({dev.client_id}); none found in published config"
    )
    idx_child = _find_override_index(overrides, CHILD_GROUP)
    idx_parent = _find_override_index(overrides, PARENT_GROUP)
    idx_other = _find_override_index(overrides, OTHER_GROUP)
    idx_phantom = _find_override_index(overrides, PHANTOM_PRINCIPAL)
    assert idx_sp2 < idx_child < idx_parent < idx_other < idx_phantom, (
        "CUJ10 overrides must be ordered: SP2 < child-group < parent-group < other-group < phantom"
    )

    sp2_claude = _agent_map(overrides[idx_sp2])[CodingAgent.CLAUDE_CODE]
    sp2_opus_default = (sp2_claude.get("default_models") or {}).get("default_opus_model")
    assert sp2_opus_default, "SP2 override must add default_opus_model"
    sp2_headers = _lower_headers(sp2_claude.get("http_headers"))
    assert sp2_headers.get("x-ug-order") == "sp2", sp2_headers
    assert sp2_headers.get("x-ug-sp2") == "yes", sp2_headers

    child_claude = _agent_map(overrides[idx_child])[CodingAgent.CLAUDE_CODE]
    child_claude_models = _model_list(child_claude)
    assert child_claude_models and child_claude_models != base_claude_models, (
        "child-group override must replace Claude models with a list distinct from base"
    )
    child_claude_default = (child_claude.get("default_models") or {}).get("default_model")
    assert child_claude_default and child_claude_default != base_claude_default, (
        "child-group override must set a Claude default_model distinct from base"
    )
    assert (child_claude.get("tracing") or {}).get("enabled") is True
    child_headers = _lower_headers(child_claude.get("http_headers"))
    assert child_headers.get("x-ug-order") == "child", child_headers
    assert child_headers.get("x-ug-group") == "child", child_headers

    parent_agents = _agent_map(overrides[idx_parent])
    assert CodingAgent.GITHUB_COPILOT in parent_agents, (
        "parent-group override must append CODING_AGENT_GITHUB_COPILOT"
    )
    parent_headers = _lower_headers(parent_agents[CodingAgent.CLAUDE_CODE].get("http_headers"))
    assert parent_headers.get("x-ug-group") == "parent", parent_headers
    assert parent_headers.get("x-ug-transitive") == "yes", parent_headers

    other_override = overrides[idx_other]
    assert other_override.get("default_agent") == CodingAgent.CODEX
    other_codex = _agent_map(other_override)[CodingAgent.CODEX]
    other_codex_default = (other_codex.get("default_models") or {}).get("default_model")
    assert other_codex_default and other_codex_default != base_codex_default
    assert _lower_headers(other_codex.get("http_headers")).get("x-ug-other") == "yes"
    other_codex_native = (other_codex.get("agent_native_config") or {}).get("codex", {})
    assert other_codex_native.get("config", {}).get("model_reasoning_effort") == "medium"
    assert other_codex_native.get("requirements", {}).get("allowed_sandbox_modes") == [
        "workspace-write",
        "read-only",
    ]

    phantom_claude = _agent_map(overrides[idx_phantom])[CodingAgent.CLAUDE_CODE]
    assert _lower_headers(phantom_claude.get("http_headers")).get("x-ug-phantom") == "yes"

    return FixtureContract(
        published=published,
        base_claude_models=base_claude_models,
        base_claude_default=base_claude_default,
        base_claude_sonnet=base_claude_sonnet,
        base_codex_default=base_codex_default,
        sp2_opus_default=sp2_opus_default,
        child_claude_models=child_claude_models,
        child_claude_default=child_claude_default,
        other_codex_default=other_codex_default,
        admin=admin,
        dev=dev,
    )


def _strip_volatile_policy(policy: dict[str, Any]) -> dict[str, Any]:
    config = dict(policy.get("config") or {})
    config.pop("retrieved_time", None)
    return {
        "workspace": policy.get("workspace"),
        "config": config,
    }


def _read_workspace_policy() -> dict[str, Any]:
    assert WORKSPACE_POLICY_PATH.is_file(), f"Missing {WORKSPACE_POLICY_PATH}"
    return json.loads(WORKSPACE_POLICY_PATH.read_text(encoding="utf-8"))


def _read_claude_managed() -> dict[str, Any]:
    assert CLAUDE_MANAGED_SETTINGS_PATH.is_file(), f"Missing {CLAUDE_MANAGED_SETTINGS_PATH}"
    return json.loads(CLAUDE_MANAGED_SETTINGS_PATH.read_text(encoding="utf-8"))


def _read_user_managed_cache(session: UserSession) -> dict[str, Any]:
    path = session.home / ".ucode" / "managed-config.json"
    assert path.is_file(), f"Missing {path}"
    return json.loads(path.read_text(encoding="utf-8"))


def _assert_no_overrides_persisted(session: UserSession) -> None:
    if WORKSPACE_POLICY_PATH.is_file():
        policy = json.loads(WORKSPACE_POLICY_PATH.read_text(encoding="utf-8"))
        assert "overrides" not in policy, policy
        assert "overrides" not in (policy.get("config") or {}), policy
    user_cache = session.home / ".ucode" / "managed-config.json"
    if user_cache.is_file():
        cached = json.loads(user_cache.read_text(encoding="utf-8"))
        assert "overrides" not in cached, cached
        assert "overrides" not in (cached.get("config") or {}), cached
    if CLAUDE_MANAGED_SETTINGS_PATH.is_file():
        assert "overrides" not in _read_claude_managed()


def _machine_snapshot() -> dict[str, str | None]:
    paths = (
        WORKSPACE_POLICY_PATH,
        AGENTS_STATE_PATH,
        CLAUDE_MANAGED_SETTINGS_PATH,
        CODEX_REQUIREMENTS_PATH,
        CODEX_CONFIG_PATH,
        CODEX_CATALOG_PATH,
    )
    return {
        str(path): path.read_text(encoding="utf-8") if path.is_file() else None for path in paths
    }


def _clean_state(session: UserSession) -> None:
    """Revert machine-wide and isolated user state between cases."""
    sudo = shutil.which("sudo")
    if AGENTS_STATE_PATH.exists() or any(path.exists() for path in MANAGED_PATHS):
        if sudo:
            session.run("-n", str(session.binary), "revert", binary=Path(sudo), ok=False)
    if sudo:
        leftovers = [
            str(path)
            for path in (
                WORKSPACE_POLICY_PATH,
                AGENTS_STATE_PATH,
                CLAUDE_MANAGED_SETTINGS_PATH,
                CODEX_REQUIREMENTS_PATH,
                CODEX_CONFIG_PATH,
                CODEX_CATALOG_PATH,
                *MANAGED_PATHS,
            )
            if path.exists()
        ]
        if leftovers:
            session.run("-n", "rm", "-f", *leftovers, binary=Path(sudo), ok=False)
        if CLAUDE_MANAGED_PLUGINS_DIR.exists():
            session.run("-n", "rm", "-rf", str(CLAUDE_MANAGED_PLUGINS_DIR), binary=Path(sudo))
    for subdir in (".ucode", ".claude", ".codex"):
        target = session.home / subdir
        if target.exists():
            shutil.rmtree(target)


@contextmanager
def _session_env(session: UserSession, **updates: str | None):
    previous = {key: session.env.get(key) for key in updates}
    try:
        for key, value in updates.items():
            if value is None:
                session.env.pop(key, None)
            else:
                session.env[key] = value
        yield
    finally:
        for key, old in previous.items():
            if old is None:
                session.env.pop(key, None)
            else:
                session.env[key] = old


def _assert_sp2_stacked_policy(policy: dict[str, Any], contract: FixtureContract) -> None:
    config = policy["config"]
    assert "overrides" not in config, config
    assert config.get("default_agent") == CodingAgent.CLAUDE_CODE, config
    agents = _agent_map(config)
    assert set(agents) >= {
        CodingAgent.CLAUDE_CODE,
        CodingAgent.CODEX,
        CodingAgent.GITHUB_COPILOT,
    }, agents.keys()

    claude = agents[CodingAgent.CLAUDE_CODE]
    headers = _lower_headers(claude.get("http_headers"))
    assert headers["x-ug-base"] == "base", headers
    assert headers["x-ug-order"] == "sp2", headers
    assert headers["x-ug-sp2"] == "yes", headers
    assert headers["x-ug-group"] == "child", headers
    assert headers["x-ug-transitive"] == "yes", headers

    assert _model_list(claude) == contract.child_claude_models, claude
    defaults = claude.get("default_models") or {}
    assert defaults.get("default_model") == contract.child_claude_default, defaults
    assert defaults.get("default_sonnet_model") == contract.base_claude_sonnet, defaults
    assert defaults.get("default_opus_model") == contract.sp2_opus_default, defaults
    assert (claude.get("tracing") or {}).get("enabled") is True, claude


def _assert_sp2_claude_managed_settings(
    settings: dict[str, Any], contract: FixtureContract
) -> None:
    assert settings.get("cleanupPeriodDays") == 30, settings
    env = settings.get("env") or {}
    assert env.get("UG_E2E_BASE_KEEP") == "keep", env
    assert env.get("UG_E2E_MERGE_KEY") == "sp2", env
    assert env.get("UG_E2E_ADDED_KEY") == "added", env
    assert "UG_E2E_DROP_ME" not in env, env
    assert (env.get("ANTHROPIC_DEFAULT_SONNET_MODEL") or "").removesuffix(
        "[1m]"
    ) == contract.base_claude_sonnet, env
    assert (env.get("ANTHROPIC_DEFAULT_OPUS_MODEL") or "").removesuffix(
        "[1m]"
    ) == contract.sp2_opus_default, env
    assert env.get("CLAUDE_CODE_ENABLE_TELEMETRY") == "1", env

    custom_headers = _parse_anthropic_custom_headers(env.get("ANTHROPIC_CUSTOM_HEADERS"))
    assert custom_headers.get("x-ug-base") == "base", custom_headers
    assert custom_headers.get("x-ug-order") == "sp2", custom_headers
    assert custom_headers.get("x-ug-sp2") == "yes", custom_headers
    assert custom_headers.get("x-ug-group") == "child", custom_headers
    assert custom_headers.get("x-ug-transitive") == "yes", custom_headers

    picker_models = [
        option["model"].removesuffix("[1m]")
        for option in (settings.get("modelPicker") or {}).get("options") or []
    ]
    assert picker_models == contract.child_claude_models, picker_models


class TestCujOverrides(BaseCujTest):
    WORKSPACE_URL = WORKSPACE_URL
    CLIENT_ID_ENV = ADMIN_CLIENT_ID_ENV
    CLIENT_SECRET_ENV = ADMIN_CLIENT_SECRET_ENV

    @pytest.fixture(scope="class")
    @classmethod
    def shared_ug(cls):
        """Install the checked-out ug outside /home so `ug configure --global` accepts it."""
        sudo = shutil.which("sudo")
        uv = shutil.which("uv")
        assert sudo, "CUJ10 --global checks need sudo."
        assert uv, "CUJ10 --global checks need uv on PATH."
        repo_root = Path(__file__).resolve().parents[2]
        root = Path("/opt") / f"ug-cuj10-{fresh_id()}"
        subprocess.run(
            [sudo, "-n", "install", "-d", "-m", "0755", "-o", str(os.getuid()), str(root)],
            check=True,
            timeout=30,
        )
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
            yield binary
        finally:
            subprocess.run([sudo, "-n", "rm", "-rf", str(root)], check=False, timeout=60)

    @pytest.fixture(scope="class")
    @classmethod
    def dev_client(cls) -> WorkspaceClient:
        return make_workspace_client(cls.WORKSPACE_URL, DEV_CLIENT_ID_ENV, DEV_CLIENT_SECRET_ENV)

    @pytest.fixture(scope="class")
    @classmethod
    def contract(cls, cuj, dev_client) -> FixtureContract:
        _, workspace, _ = cuj
        admin_id = _scim_identity(workspace.client, ADMIN_CLIENT_ID_ENV)
        dev_id = _scim_identity(dev_client, DEV_CLIENT_ID_ENV)
        return _validate_fixture(workspace.config(), admin_id, dev_id)

    @pytest.fixture(autouse=True)
    def clean_case_state(self, cuj, shared_ug):
        session, _, _ = cuj
        original_binary = session.binary
        original_path = session.env.get("PATH", "")
        session.binary = shared_ug
        session.env["PATH"] = os.pathsep.join([str(shared_ug.parent), original_path])
        _clean_state(session)
        try:
            yield
        finally:
            try:
                _clean_state(session)
            finally:
                session.binary = original_binary
                session.env["PATH"] = original_path

    def _use_sp(self, session: UserSession, client: WorkspaceClient) -> None:
        session.install_bearer(bearer(client))

    def _configure_global(
        self,
        session: UserSession,
        client: WorkspaceClient,
        *extra_args: str,
        ok: bool = True,
    ):
        self._use_sp(session, client)
        return session.run(
            "configure",
            "--global",
            "--workspace",
            self.WORKSPACE_URL,
            "--skip-upgrade",
            "--disable-databricks-ai-tools",
            *extra_args,
            timeout=240,
            ok=ok,
        )

    def test_api_visibility_and_permission_boundaries(self, cuj, dev_client, contract):
        """Admin SP sees raw overrides on GET; non-admin SP gets overrides stripped and 403 on foreign targets."""
        _, workspace, _ = cuj

        admin_list = workspace.client.api_client.do("GET", CONFIGS_PATH)["coding_agent_configs"][0]
        assert len(admin_list.get("overrides") or []) >= 5, admin_list

        dev_list = dev_client.api_client.do("GET", CONFIGS_PATH)["coding_agent_configs"][0]
        assert not (dev_list.get("overrides") or []), dev_list

        for client in (workspace.client, dev_client):
            resolved = client.api_client.do("GET", RESOLVE_PATH)["coding_agent_config"]
            assert not (resolved.get("overrides") or []), resolved

        with pytest.raises(PermissionDenied):
            dev_client.api_client.do(
                "GET", RESOLVE_PATH, query={"principal": contract.admin.client_id}
            )
        with pytest.raises(PermissionDenied):
            dev_client.api_client.do("GET", RESOLVE_PATH, query={"groups": [OTHER_GROUP]})

    def test_sp1_admin_self_resolve_writes_base_and_strips_overrides(self, cuj, contract):
        """Admin SP belongs to no override groups: untargeted global configure writes pure base and never persists overrides."""
        session, workspace, _ = cuj
        self._configure_global(session, workspace.client)

        _assert_no_overrides_persisted(session)
        policy = _read_workspace_policy()
        config = policy["config"]
        assert config["default_agent"] == CodingAgent.CLAUDE_CODE
        agents = _agent_map(config)
        assert set(agents) == {CodingAgent.CLAUDE_CODE, CodingAgent.CODEX}, agents.keys()

        claude_headers = _lower_headers(agents[CodingAgent.CLAUDE_CODE].get("http_headers"))
        assert claude_headers["x-ug-base"] == "base"
        assert claude_headers["x-ug-order"] == "base"
        assert "x-ug-sp2" not in claude_headers
        assert "x-ug-group" not in claude_headers
        assert "x-ug-transitive" not in claude_headers

        settings = _read_claude_managed()
        assert settings.get("cleanupPeriodDays") == 14, settings
        env = settings.get("env") or {}
        assert env.get("UG_E2E_BASE_KEEP") == "keep", env
        assert env.get("UG_E2E_MERGE_KEY") == "base", env
        assert env.get("UG_E2E_DROP_ME") == "gone", env
        assert "UG_E2E_ADDED_KEY" not in env, env
        assert env.get("CLAUDE_CODE_ENABLE_TELEMETRY") != "1", env

        picker_models = [
            option["model"].removesuffix("[1m]")
            for option in (settings.get("modelPicker") or {}).get("options") or []
        ]
        assert picker_models == contract.base_claude_models, picker_models

    def test_sp2_self_resolve_stacks_principal_child_and_transitive_parent(
        self, cuj, dev_client, contract
    ):
        """Non-admin SP2 self-resolve stacks SP2 + child-group + transitive parent-group top-down."""
        session, _, _ = cuj
        self._configure_global(session, dev_client)

        _assert_no_overrides_persisted(session)
        _assert_sp2_stacked_policy(_read_workspace_policy(), contract)
        _assert_sp2_claude_managed_settings(_read_claude_managed(), contract)

    def test_admin_principal_targeting_matches_sp2_and_normalizes_aliases(
        self, cuj, dev_client, contract
    ):
        """Admin --principal <SP2> matches SP2 self-resolve; numeric ID and mixed case normalize identically; SP2 may target own aliases."""
        session, workspace, _ = cuj

        self._configure_global(session, dev_client)
        sp2_self_policy = _strip_volatile_policy(_read_workspace_policy())
        sp2_self_claude = _read_claude_managed()

        _clean_state(session)
        self._configure_global(session, workspace.client, "--principal", contract.dev.client_id)
        _assert_no_overrides_persisted(session)
        assert _strip_volatile_policy(_read_workspace_policy()) == sp2_self_policy
        assert _read_claude_managed() == sp2_self_claude

        _clean_state(session)
        self._configure_global(
            session, workspace.client, "--principal", f"  {contract.dev.client_id.upper()}  "
        )
        assert _strip_volatile_policy(_read_workspace_policy()) == sp2_self_policy

        _clean_state(session)
        self._configure_global(session, workspace.client, "--principal", contract.dev.numeric_id)
        assert _strip_volatile_policy(_read_workspace_policy()) == sp2_self_policy

        for own_alias in (contract.dev.client_id, contract.dev.numeric_id):
            _clean_state(session)
            self._configure_global(session, dev_client, "--principal", own_alias)
            assert _strip_volatile_policy(_read_workspace_policy()) == sp2_self_policy

    def test_group_targeting_transitive_expansion_and_multi_group_stacking(
        self, cuj, dev_client, contract
    ):
        """--group resolves direct + transitive groups, Codex native config, and multi-group top-down precedence."""
        session, workspace, _ = cuj

        # Child group expands transitively to parent-group, excluding SP2's principal override.
        self._configure_global(session, workspace.client, "--group", CHILD_GROUP)
        child_policy = _read_workspace_policy()
        child_agents = _agent_map(child_policy["config"])
        assert CodingAgent.GITHUB_COPILOT in child_agents
        child_headers = _lower_headers(child_agents[CodingAgent.CLAUDE_CODE].get("http_headers"))
        assert child_headers["x-ug-order"] == "child", child_headers
        assert child_headers["x-ug-group"] == "child", child_headers
        assert child_headers["x-ug-transitive"] == "yes", child_headers
        assert "x-ug-sp2" not in child_headers
        child_claude_settings = _read_claude_managed()
        assert child_claude_settings.get("cleanupPeriodDays") == 14
        assert (child_claude_settings.get("env") or {}).get("UG_E2E_DROP_ME") == "gone"

        # Non-admin SP2 may target its own direct and inherited groups.
        for own_group in (CHILD_GROUP, PARENT_GROUP):
            _clean_state(session)
            self._configure_global(session, dev_client, "--group", own_group)
            assert CodingAgent.GITHUB_COPILOT in _agent_map(_read_workspace_policy()["config"])

        # Admin resolves unowned group: swaps default_agent to Codex and writes Codex native config.
        _clean_state(session)
        self._configure_global(session, workspace.client, "--group", OTHER_GROUP)
        other_policy = _read_workspace_policy()["config"]
        assert other_policy["default_agent"] == CodingAgent.CODEX, other_policy
        other_codex = _agent_map(other_policy)[CodingAgent.CODEX]
        assert _lower_headers(other_codex.get("http_headers")).get("x-ug-other") == "yes"
        assert (other_codex.get("default_models") or {}).get(
            "default_model"
        ) == contract.other_codex_default

        codex_cfg = tomllib.loads(CODEX_CONFIG_PATH.read_text(encoding="utf-8"))
        codex_req = tomllib.loads(CODEX_REQUIREMENTS_PATH.read_text(encoding="utf-8"))
        assert codex_cfg.get("model_reasoning_effort") == "medium", codex_cfg
        assert codex_req.get("allowed_sandbox_modes") == ["workspace-write", "read-only"], codex_req

        # Multi-group comma-separated targeting with trimming, deduping, and top-down precedence.
        _clean_state(session)
        self._configure_global(
            session,
            workspace.client,
            "--group",
            f" {PARENT_GROUP}, {OTHER_GROUP} , {PARENT_GROUP} ",
        )
        multi_policy = _read_workspace_policy()["config"]
        multi_agents = _agent_map(multi_policy)
        assert multi_policy["default_agent"] == CodingAgent.CODEX, multi_policy
        assert CodingAgent.GITHUB_COPILOT in multi_agents
        multi_claude_headers = _lower_headers(
            multi_agents[CodingAgent.CLAUDE_CODE].get("http_headers")
        )
        assert multi_claude_headers.get("x-ug-group") == "parent", multi_claude_headers
        assert multi_claude_headers.get("x-ug-transitive") == "yes", multi_claude_headers
        multi_codex_headers = _lower_headers(multi_agents[CodingAgent.CODEX].get("http_headers"))
        assert multi_codex_headers.get("x-ug-other") == "yes", multi_codex_headers

    def test_phantom_and_unmatched_principals_as_admin(self, cuj):
        """Non-existent literal principal strings still match; unmatched principals resolve to base."""
        session, workspace, _ = cuj

        self._configure_global(session, workspace.client, "--principal", PHANTOM_PRINCIPAL)
        phantom_agents = _agent_map(_read_workspace_policy()["config"])
        assert (
            _lower_headers(phantom_agents[CodingAgent.CLAUDE_CODE].get("http_headers")).get(
                "x-ug-phantom"
            )
            == "yes"
        )
        phantom_settings = _read_claude_managed()
        assert phantom_settings.get("cleanupPeriodDays") == 7, phantom_settings
        phantom_env = phantom_settings.get("env") or {}
        assert phantom_env.get("UG_E2E_PHANTOM") == "matched", phantom_env
        assert "UG_E2E_DROP_ME" not in phantom_env, phantom_env

        _clean_state(session)
        self._configure_global(session, workspace.client, "--principal", UNMATCHED_PRINCIPAL)
        unmatched_agents = _agent_map(_read_workspace_policy()["config"])
        assert set(unmatched_agents) == {CodingAgent.CLAUDE_CODE, CodingAgent.CODEX}
        unmatched_headers = _lower_headers(
            unmatched_agents[CodingAgent.CLAUDE_CODE].get("http_headers")
        )
        assert unmatched_headers["x-ug-order"] == "base"
        assert "x-ug-phantom" not in unmatched_headers

    def test_non_admin_unauthorized_targets_fail_closed_without_writes(
        self, cuj, dev_client, contract
    ):
        """Non-admin SP2 targeting another principal or unowned group exits 4 with no fallback and no writes."""
        session, _, _ = cuj

        # Seed a clean baseline snapshot so we prove failed calls never mutate disk state.
        before = _machine_snapshot()
        assert all(value is None for value in before.values()), before

        unauthorized_targets = [
            ("--principal", contract.admin.client_id),
            ("--group", OTHER_GROUP),
            ("--group", f"{CHILD_GROUP},{OTHER_GROUP}"),
        ]
        for flag, value in unauthorized_targets:
            result = self._configure_global(session, dev_client, flag, value, ok=False)
            assert result.returncode == EXIT_FETCH, (flag, value, result.stdout, result.stderr)
            assert _machine_snapshot() == before

        # A failed targeted run must not leak target state into a subsequent untargeted run.
        self._configure_global(session, dev_client)
        _assert_sp2_stacked_policy(_read_workspace_policy(), contract)

    def test_scope_and_mdm_flag_parity(self, cuj, dev_client, contract):
        """--global --mdm, --global --mdm --dry-run, and UG_SKIP_OS_SETTINGS=1 self-resolve SP2; --user is refused on managed workspaces."""
        session, _, _ = cuj

        # --global --mdm --dry-run resolves without writing machine files or persisting mdm_os.
        before = _machine_snapshot()
        self._configure_global(session, dev_client, "--mdm", "--dry-run")
        assert _machine_snapshot() == before

        # --global --mdm still self-resolves SP2 (PR #2265) and persists mdm_os.
        self._configure_global(session, dev_client, "--mdm")
        mdm_policy = _read_workspace_policy()
        assert mdm_policy.get("mdm_os") == "Linux", mdm_policy
        _assert_sp2_stacked_policy(mdm_policy, contract)
        mdm_claude = _read_claude_managed()
        _assert_sp2_claude_managed_settings(mdm_claude, contract)
        mdm_headers = _parse_anthropic_custom_headers(
            (mdm_claude.get("env") or {}).get("ANTHROPIC_CUSTOM_HEADERS")
        )
        assert "mdm" in mdm_headers.get("user-agent", ""), mdm_headers

        # --user is refused on a workspace that publishes a managed config, writing nothing.
        _clean_state(session)
        self._use_sp(session, dev_client)
        user_result = session.run(
            "configure",
            "--user",
            "--workspace",
            self.WORKSPACE_URL,
            "--skip-upgrade",
            "--disable-databricks-ai-tools",
            timeout=240,
            ok=False,
        )
        assert user_result.returncode != 0, (user_result.stdout, user_result.stderr)
        assert "managed config" in (user_result.stdout + user_result.stderr).lower()
        assert not WORKSPACE_POLICY_PATH.exists()
        assert not CLAUDE_MANAGED_SETTINGS_PATH.exists()

        # Bare configure under UG_SKIP_OS_SETTINGS=1 self-resolves SP2 into user cache.
        _clean_state(session)
        self._use_sp(session, dev_client)
        with _session_env(session, UG_SKIP_OS_SETTINGS="1"):
            session.run(
                "configure",
                "--workspace",
                self.WORKSPACE_URL,
                "--skip-upgrade",
                "--disable-databricks-ai-tools",
                timeout=240,
            )
        assert not WORKSPACE_POLICY_PATH.exists()
        assert not CLAUDE_MANAGED_SETTINGS_PATH.exists()
        _assert_no_overrides_persisted(session)
        _assert_sp2_stacked_policy(_read_user_managed_cache(session), contract)

    def test_cli_target_validation_exits_usage_without_writes(self, cuj, dev_client, contract):
        """Invalid target flag combinations exit 2 before touching the workspace or host."""
        session, workspace, _ = cuj
        draft = session.home / "draft.json"
        draft.write_text(json.dumps({"default_agent": CodingAgent.CLAUDE_CODE}), encoding="utf-8")
        before = _machine_snapshot()

        invalid_invocations = [
            (
                workspace.client,
                [
                    "configure",
                    "--global",
                    "--workspace",
                    self.WORKSPACE_URL,
                    "--principal",
                    contract.dev.client_id,
                    "--group",
                    CHILD_GROUP,
                ],
            ),
            (
                dev_client,
                [
                    "configure",
                    "--user",
                    "--workspace",
                    self.WORKSPACE_URL,
                    "--principal",
                    contract.dev.client_id,
                ],
            ),
            (
                workspace.client,
                [
                    "configure",
                    "--global",
                    "--workspace",
                    self.WORKSPACE_URL,
                    "--principal",
                    "   ",
                ],
            ),
            (
                workspace.client,
                [
                    "configure",
                    "--global",
                    "--dry-run",
                    "--workspace",
                    self.WORKSPACE_URL,
                    "--from-file",
                    str(draft),
                    "--group",
                    CHILD_GROUP,
                ],
            ),
        ]
        for client, args in invalid_invocations:
            self._use_sp(session, client)
            result = session.run(*args, ok=False)
            assert result.returncode == EXIT_USAGE, (args, result.stdout, result.stderr)
            assert _machine_snapshot() == before

    @pytest.mark.claude
    @pytest.mark.codex
    def test_live_wire_inference_reflects_sp2_overrides_vs_sp1_base(
        self, cuj, dev_client, contract
    ):
        """Real Claude and Codex gateway turns carry SP2's overridden model + headers vs SP1's base."""
        session, workspace, recorder = cuj

        # 1. SP2 headless configure + live Claude & Codex turns through recorder.
        self._use_sp(session, dev_client)
        recorder.configure_session(
            session,
            ["configure", "--skip-upgrade", "--disable-databricks-ai-tools"],
        )
        claude_task = claude_file_task(session)
        sp2_claude_cp = recorder.checkpoint()
        recorder.prepare_launch()
        sp2_claude_result = session.run(
            CLAUDE,
            "-p",
            claude_task.prompt,
            "--output-format",
            "json",
            "--allowedTools",
            "Read",
            timeout=240,
        )
        claude_task.assert_headless_answer(CLAUDE, sp2_claude_result)
        assert_claude_headless_model(sp2_claude_result, contract.child_claude_default)
        assert_inference_evidence(
            recorder, sp2_claude_cp, CLAUDE, claude_task, contract.child_claude_default
        )
        sp2_claude_reqs = [
            req
            for req in recorder.requests_after(sp2_claude_cp)
            if req.method == "POST" and req.path == INFERENCE_PATHS[CLAUDE]
        ]
        assert sp2_claude_reqs
        assert any(
            req.headers.get("x-ug-order") == "sp2"
            and req.headers.get("x-ug-sp2") == "yes"
            and req.headers.get("x-ug-group") == "child"
            and req.headers.get("x-ug-transitive") == "yes"
            and req.headers.get("x-ug-base") == "base"
            for req in sp2_claude_reqs
        ), [req.headers for req in sp2_claude_reqs]

        codex_task = FileTask(session)
        sp2_codex_cp = recorder.checkpoint()
        recorder.prepare_launch()
        sp2_codex_result = session.run(
            CODEX,
            "--",
            "exec",
            "--skip-git-repo-check",
            "--json",
            codex_task.prompt,
            timeout=240,
        )
        codex_task.assert_headless_answer(CODEX, sp2_codex_result)
        assert_completed_task_model(session, CODEX, codex_task.value, contract.base_codex_default)
        assert_inference_evidence(
            recorder, sp2_codex_cp, CODEX, codex_task, contract.base_codex_default
        )
        sp2_codex_reqs = [
            req
            for req in recorder.requests_after(sp2_codex_cp)
            if req.method == "POST" and req.path == INFERENCE_PATHS[CODEX]
        ]
        assert any(req.headers.get("x-ug-base") == "base" for req in sp2_codex_reqs), [
            req.headers for req in sp2_codex_reqs
        ]

        # 2. SP1 headless configure + live Claude turn proves base model + base headers on the wire.
        _clean_state(session)
        self._use_sp(session, workspace.client)
        recorder.configure_session(
            session,
            ["configure", "--skip-upgrade", "--disable-databricks-ai-tools"],
        )
        base_task = claude_file_task(session)
        sp1_claude_cp = recorder.checkpoint()
        recorder.prepare_launch()
        sp1_claude_result = session.run(
            CLAUDE,
            "-p",
            base_task.prompt,
            "--output-format",
            "json",
            "--allowedTools",
            "Read",
            timeout=240,
        )
        base_task.assert_headless_answer(CLAUDE, sp1_claude_result)
        assert_claude_headless_model(sp1_claude_result, contract.base_claude_default)
        assert_inference_evidence(
            recorder, sp1_claude_cp, CLAUDE, base_task, contract.base_claude_default
        )
        sp1_claude_reqs = [
            req
            for req in recorder.requests_after(sp1_claude_cp)
            if req.method == "POST" and req.path == INFERENCE_PATHS[CLAUDE]
        ]
        assert any(
            req.headers.get("x-ug-order") == "base"
            and req.headers.get("x-ug-base") == "base"
            and "x-ug-sp2" not in req.headers
            and "x-ug-transitive" not in req.headers
            for req in sp1_claude_reqs
        ), [req.headers for req in sp1_claude_reqs]
