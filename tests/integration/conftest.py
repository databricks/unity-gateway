"""Standalone fixtures: application state is created only by installed CLI commands."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

import pytest
from utils import model_names
from utils.desktop import desktop_config_library
from utils.evidence import fresh_id
from utils.harness import UserSession
from utils.managed import (
    MANAGED_CONFIGS_PATH,
    UNITY_GATEWAY_POLICY_PATH,
    assert_no_managed_config,
)

AGENT_BINARIES = {"antigravity": "agy", "vscode": "code"}


def pytest_configure(config):
    # The confcutdir excludes the root conftest, so load the CI quarantine plugin here; the
    # suite runs with only this directory on sys.path, so add the repository root first.
    root = str(Path(__file__).resolve().parents[2])
    if root not in sys.path:
        sys.path.insert(0, root)
    config.pluginmanager.import_plugin("tests.quarantine")
    config.pluginmanager.import_plugin("tests.retry_budget")


def pytest_collection_modifyitems(config, items):
    agents = os.environ.get("UG_INTEGRATION_AGENTS", "claude,codex").split(",")
    selected, deselected = [], []
    for item in items:
        # Fail if someone accidentally invokes this under the unit-test fixtures.
        if "monkeypatch" in item.fixturenames:
            raise pytest.UsageError("Use the integration runner; unit fixtures were inherited.")
        if any(
            item.get_closest_marker(a) and a not in agents
            for a in (
                "claude",
                "codex",
                "opencode",
                "kilo",
                "pi",
                "copilot",
                "antigravity",
                "vscode",
            )
        ):
            deselected.append(item)
        else:
            selected.append(item)
    kept = selected
    if os.environ.get("UG_LIVE_SHARD"):
        # The suite runs with only this directory on sys.path; the live shard planner lives
        # beside the unit one at the repository root.
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        from tests import live_shard

        kept, dropped, report = live_shard.plan_items(
            os.environ["UG_LIVE_SHARD_LANE"], os.environ["UG_LIVE_SHARD"], selected
        )
        deselected.extend(dropped)
        _live_shard_state.update(
            report=report,
            mine={item.nodeid for item in deselected},
            marker_deselected={},
        )
    items[:] = kept
    config.hook.pytest_deselected(items=deselected)


# Under UG_LIVE_SHARD, the marker filter (and --deselect) still runs after this conftest, so the
# observer records those drops per file for the coverage proof.
_live_shard_state: dict = {}


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    model_names.hide_in_report(report)
    return report


def pytest_deselected(items):
    if not _live_shard_state or not os.environ.get("UG_LIVE_SHARD_REPORT"):
        return
    marker_deselected = _live_shard_state["marker_deselected"]
    for item in items:
        if item.nodeid in _live_shard_state["mine"]:
            continue
        path = item.nodeid.split("::", 1)[0]
        marker_deselected[path] = marker_deselected.get(path, 0) + 1


def pytest_sessionfinish(session, exitstatus):
    if not _live_shard_state or not os.environ.get("UG_LIVE_SHARD_REPORT"):
        return
    from tests import live_shard

    live_shard.write_report(
        os.environ["UG_LIVE_SHARD_REPORT"],
        _live_shard_state["report"],
        _live_shard_state["marker_deselected"],
    )


@pytest.fixture(scope="session")
def installed_binary():
    raw = os.environ.get("UG_INTEGRATION_BIN")
    if not raw or not Path(raw).is_file():
        pytest.fail("Run scripts/run_integration.py to install the version under test.")
    return Path(raw)


@pytest.fixture(scope="session")
def workspace():
    value = os.environ.get("UCODE_TEST_WORKSPACE", "").strip().rstrip("/")
    if not value.startswith("https://") or not os.environ.get("DATABRICKS_BEARER", "").strip():
        pytest.fail("Live integration requires UCODE_TEST_WORKSPACE and DATABRICKS_BEARER.")
    return value


@pytest.fixture(scope="session")
def unmanaged_workspace(workspace):
    """Require a real no-config workspace, without injecting or changing its policy."""
    request = urllib.request.Request(
        workspace + MANAGED_CONFIGS_PATH,
        headers={"Authorization": f"Bearer {os.environ['DATABRICKS_BEARER']}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        # Like the product, accept NOT_FOUND as no published config. Auth failures
        # and other HTTP errors do not establish the unmanaged prerequisite.
        if error.code != 404:
            raise
        return workspace
    assert_no_managed_config(payload)
    return workspace


@pytest.fixture(scope="session")
def second_workspace(workspace):
    value = os.environ.get("UCODE_TEST_SECOND_WORKSPACE", "").strip().rstrip("/")
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not os.environ.get("DATABRICKS_SECOND_BEARER", "").strip()
    ):
        pytest.fail(
            "Workspace-switch CUJs require --second-workspace (or UCODE_TEST_SECOND_WORKSPACE) "
            "and DATABRICKS_SECOND_BEARER for that workspace."
        )
    if parsed.hostname == urlparse(workspace).hostname:
        pytest.fail("Workspace-switch CUJs require two distinct workspace hosts.")
    return value


@contextlib.contextmanager
def case_directory(prefix: str, parent: Path | None):
    if os.name != "nt":
        with tempfile.TemporaryDirectory(prefix=prefix, dir=parent) as path:
            yield path
        return
    # mkdtemp's 0o700 becomes an owner-only ACL on Windows, which Codex's sandbox can't read.
    path = Path(parent or tempfile.gettempdir()) / f"{prefix}{fresh_id()}"
    path.mkdir()
    try:
        yield str(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def session(request, installed_binary):
    # Codex rejects helper installation beneath /tmp. Keep the disposable home
    # under the runner's own directory, never in the developer's agent folders.
    root = Path(os.environ["UG_INTEGRATION_RUN_DIR"])
    case = re.sub(r"[^a-zA-Z0-9_.-]", "_", request.node.name)
    project_parent = root if os.name == "nt" else None
    with (
        case_directory("case-", root) as temporary,
        case_directory("ug-integration-project-", project_parent) as project,
    ):
        # Agents walk parent directories for project settings. Keeping cwd out
        # of the checkout prevents its .claude/AGENTS.md from influencing a run.
        user = UserSession(
            Path(temporary), Path(project), installed_binary, root / "artifacts" / case
        )
        if os.name == "nt":
            app_data = user.home / "AppData/Roaming"
            local_app_data = user.home / "AppData/Local"
            case_temp = local_app_data / "Temp"
            for path in (app_data, local_app_data, case_temp):
                path.mkdir(parents=True, exist_ok=True)
            user.env.update(
                {
                    "APPDATA": str(app_data),
                    "LOCALAPPDATA": str(local_app_data),
                    "TEMP": str(case_temp),
                    "TMP": str(case_temp),
                    "TMPDIR": str(case_temp),
                }
            )
            for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"):
                if value := os.environ.get(key):
                    user.env[key] = value
            user.env.setdefault("PATHEXT", ".COM;.EXE;.BAT;.CMD")
        provisioning_before = None
        if request.node.get_closest_marker("windows_desktop"):
            from utils.windows_app import windows_sandbox_provisioning_snapshot

            provisioning_before = windows_sandbox_provisioning_snapshot(user.home)
        try:
            try:
                yield user
            finally:
                if request.node.get_closest_marker("windows_desktop"):
                    from utils.windows_app import (
                        record_windows_proxy_diagnostics,
                        record_windows_sandbox_selection,
                    )

                    record_windows_sandbox_selection(user)
                    record_windows_proxy_diagnostics(user)
                    user.record(
                        "windows-sandbox-provisioning.json",
                        {
                            "before": provisioning_before,
                            "after": windows_sandbox_provisioning_snapshot(user.home),
                        },
                    )
                if os.environ.get("UG_MODEL_LEDGER"):
                    from utils.traffic_ledger import record_case_usage

                    workspace_label = (
                        None
                        if request.node.get_closest_marker("workspace_switch")
                        else "staging"
                        if os.environ.get("UG_MODEL_LEDGER") == "staging"
                        else "managed-primary"
                    )
                    try:
                        record_case_usage(user, workspace=workspace_label)
                    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                        user.record(
                            "model-ledger.json",
                            {
                                "coverage": "unmapped",
                                "responses": [],
                                "error": type(error).__name__,
                            },
                        )
        finally:
            try:
                # Restore machine-level settings through the same public CLI that
                # created them. A later fresh-home test must not inherit this setup.
                if any(
                    (user.home / ".ucode" / name).is_file()
                    for name in ("state.json", "managed-backups/manifest.json")
                ):
                    if os.name == "posix":
                        # Import PTY support only when a live-capable run actually
                        # created state that teardown must revert.
                        from utils.terminal import TerminalProcess

                        with TerminalProcess(
                            user, "ug", [str(user.binary), "revert"], "cleanup-revert"
                        ) as terminal:
                            terminal.finish()
                    else:
                        # Installation checks are noninteractive; if a regression
                        # creates state, still clean it through the installed CLI.
                        user.run("revert", timeout=120)
            finally:
                # Backstop: `ug revert` removes the workspace policy, but it can fail or be
                # skipped, and a later fresh-home case or the next run's preflight must start clean.
                sudo = shutil.which("sudo")
                if os.name == "posix" and UNITY_GATEWAY_POLICY_PATH.exists() and sudo:
                    user.run(
                        "-n",
                        "rm",
                        "-f",
                        str(UNITY_GATEWAY_POLICY_PATH),
                        binary=Path(sudo),
                        timeout=30,
                        ok=False,
                    )


@pytest.fixture
def live_session(session, workspace):
    agents = os.environ["UG_INTEGRATION_AGENTS"].split(",")
    # Agents run under their own binary names (`ug antigravity` launches `agy`).
    for binary in ["databricks", *(AGENT_BINARIES.get(agent, agent) for agent in agents)]:
        if not shutil.which(binary, path=session.env["PATH"]):
            pytest.fail(f"Required integration binary is missing: {binary}")
    session.env["DATABRICKS_BEARER"] = os.environ["DATABRICKS_BEARER"]
    return session


@pytest.fixture
def version_aware_codex_session(live_session):
    old_bin = os.environ.get("UG_INTEGRATION_OLD_CODEX_BIN_DIR")
    if os.environ.get("UG_MODEL_LEDGER") == "smart":
        assert old_bin, "The smart lane requires its isolated old Codex prefix"
    if old_bin:
        live_session.env["PATH"] = os.pathsep.join((old_bin, live_session.env["PATH"]))
    return live_session


@pytest.fixture(scope="session")
def claude_provider():
    return os.environ["UG_INTEGRATION_CLAUDE_PROVIDER"]


@pytest.fixture
def desktop_cli_profile(live_session, workspace):
    # A pre-existing Desktop directory and CLI profile are user-owned scenario inputs.
    desktop_config_library(live_session).mkdir(parents=True)
    profile = "desktop-model-labels"
    Path(live_session.env["DATABRICKS_CONFIG_FILE"]).write_text(
        f"[{profile}]\nhost = {workspace}\nauth_type = databricks-cli\n",
        encoding="utf-8",
    )
    return profile


@pytest.fixture(scope="session")
def claude_relayed_provider():
    return os.environ["UG_INTEGRATION_CLAUDE_RELAYED_PROVIDER"]


@pytest.fixture(scope="session")
def copilot_seat_provider():
    # A Model Provider Service that relays each developer's own GitHub Copilot seat.
    value = os.environ.get("UG_INTEGRATION_COPILOT_SEAT_PROVIDER", "").strip()
    if not value:
        pytest.fail("Seat relay journeys need UG_INTEGRATION_COPILOT_SEAT_PROVIDER.")
    return value


@pytest.fixture(scope="session")
def copilot_seat_github_token():
    # A GitHub token for an account with a Copilot seat; Copilot CLI reads it from GH_TOKEN.
    value = os.environ.get("UG_INTEGRATION_COPILOT_SEAT_GITHUB_TOKEN", "").strip()
    if not value:
        pytest.fail("Seat relay journeys need UG_INTEGRATION_COPILOT_SEAT_GITHUB_TOKEN.")
    return value


@pytest.fixture
def copilot_app(live_session):
    """The latest GitHub Copilot app release installed, launched once signed out to its sign-in
    wall, and a dedicated test GitHub account's sign-in restored into the fresh home (the
    COPILOT_APP_LOGIN secret); the app is closed and has never finished onboarding."""
    from utils.copilot_app import (
        AppDesktop,
        install_latest_app,
        open_signed_out,
        required_login,
        restore_login,
    )

    cache = os.environ.get("UG_INTEGRATION_COPILOT_APP_CACHE") or str(
        Path(os.environ["UG_INTEGRATION_RUN_DIR"]) / "copilot-app"
    )
    installed = install_latest_app(Path(cache))
    live_session.record("copilot-app-install.json", installed)
    with AppDesktop(live_session, installed["version"]) as desktop:
        open_signed_out(desktop)
        desktop.login = required_login()
        restore_login(desktop, desktop.login)
        yield desktop


@pytest.fixture(scope="session")
def claude_bedrock_provider():
    # A Bedrock MPS that restricts its allowed models to an explicit set (Sonnet + Opus).
    return os.environ["UG_INTEGRATION_CLAUDE_BEDROCK_PROVIDER"]


@pytest.fixture(scope="session")
def claude_foundry_provider():
    return os.environ["UG_INTEGRATION_CLAUDE_FOUNDRY_PROVIDER"]


@pytest.fixture(scope="session")
def claude_foundry_provider_model():
    return os.environ["UG_INTEGRATION_CLAUDE_FOUNDRY_PROVIDER_MODEL"]


@pytest.fixture(scope="session")
def shared_ug(installed_binary):
    """The version under test installed outside every home folder, as ``--global`` requires.

    Like ``scripts/mdm``, the Python goes in the shared location too. The runner's interpreter
    is copied there when it lives in a home folder, and the runner's frozen package set is
    installed into a new environment.
    """
    sudo = shutil.which("sudo")
    assert sudo, "The --global journey needs sudo to create a shared installation."
    root = Path("/opt") / f"ug-integration-{fresh_id()}"
    subprocess.run(
        [sudo, "-n", "install", "-d", "-m", "0755", "-o", str(os.getuid()), str(root)],
        check=True,
        timeout=30,
    )
    try:
        base = (installed_binary.parent / "python").resolve()
        if any(base.is_relative_to(home) for home in (Path("/home"), Path("/Users"))):
            shutil.copytree(base.parent.parent, root / "python", symlinks=True)
            base = root / "python" / "bin" / base.name
        venv = root / "venv"
        subprocess.run([str(base), "-m", "venv", str(venv)], check=True, timeout=120)
        frozen = Path(os.environ["UG_INTEGRATION_RUN_DIR"]) / "installed.txt"
        subprocess.run(
            [
                str(venv / "bin/python"),
                "-m",
                "pip",
                "install",
                "--no-deps",
                "--no-cache-dir",
                "--disable-pip-version-check",
                "--index-url",
                os.environ["UV_DEFAULT_INDEX"],
                "-r",
                str(frozen),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            timeout=600,
        )
        binary = venv / "bin" / installed_binary.name
        versions = [
            subprocess.run(
                [str(path), "--version"], capture_output=True, text=True, check=True, timeout=60
            ).stdout
            for path in (installed_binary, binary)
        ]
        assert versions[0] == versions[1], versions
        yield binary
    finally:
        subprocess.run([sudo, "-n", "rm", "-rf", str(root)], check=False, timeout=60)


@pytest.fixture(scope="session")
def claude_foundry_provider_default_model():
    return os.environ["UG_INTEGRATION_CLAUDE_FOUNDRY_PROVIDER_DEFAULT_MODEL"]


@pytest.fixture(scope="session")
def claude_oauth_token():
    # Real subscription OAuth token (`claude setup-token`); the relayed launch needs it to run
    # headless. Missing means the launch would fall back to a browser login, so fail rather than
    # silently pass a degraded run — the suite has no capability skips.
    token = os.environ.get("UG_INTEGRATION_CLAUDE_OAUTH_TOKEN", "").strip()
    if not token:
        pytest.fail(
            "Set CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`) to run the relayed CUJ."
        )
    return token


@pytest.fixture(scope="session")
def claude_custom_provider():
    return os.environ["UG_INTEGRATION_CLAUDE_CUSTOM_PROVIDER"]


@pytest.fixture(scope="session")
def claude_custom_provider_model():
    return os.environ["UG_INTEGRATION_CLAUDE_CUSTOM_PROVIDER_MODEL"]


@pytest.fixture(scope="session")
def claude_provider_model():
    return os.environ["UG_INTEGRATION_CLAUDE_PROVIDER_MODEL"]


@pytest.fixture(scope="session")
def claude_bedrock_allow_all_provider():
    # A Bedrock MPS with allow_all_targets and no declared targets (issue #811). The runner always
    # supplies this (default in run_integration.py); the suite has no capability skips.
    return os.environ["UG_INTEGRATION_CLAUDE_BEDROCK_ALLOW_ALL_PROVIDER"]


@pytest.fixture(scope="session")
def claude_bedrock_allow_all_model():
    # An allow_all service declares no targets, so a launch must name the Bedrock model id itself.
    return os.environ["UG_INTEGRATION_CLAUDE_BEDROCK_ALLOW_ALL_MODEL"]


@pytest.fixture(scope="session")
def claude_bedrock_mantle_provider():
    # A Bedrock Mantle MPS (allow_all, UC service credential) that serves Claude.
    return os.environ["UG_INTEGRATION_CLAUDE_BEDROCK_MANTLE_PROVIDER"]


@pytest.fixture(scope="session")
def claude_bedrock_mantle_model():
    return os.environ["UG_INTEGRATION_CLAUDE_BEDROCK_MANTLE_MODEL"]


@pytest.fixture(scope="session")
def codex_bedrock_runtime_provider():
    # A Bedrock runtime MPS (allow_all, UC service credential) that serves GPT over Responses.
    return os.environ["UG_INTEGRATION_CODEX_BEDROCK_RUNTIME_PROVIDER"]


@pytest.fixture(scope="session")
def codex_bedrock_runtime_model():
    return os.environ["UG_INTEGRATION_CODEX_BEDROCK_RUNTIME_MODEL"]


@pytest.fixture(scope="session")
def codex_bedrock_mantle_provider():
    # A Bedrock Mantle MPS (allow_all, UC service credential) that serves GPT over Responses.
    return os.environ["UG_INTEGRATION_CODEX_BEDROCK_MANTLE_PROVIDER"]


@pytest.fixture(scope="session")
def codex_bedrock_mantle_model():
    return os.environ["UG_INTEGRATION_CODEX_BEDROCK_MANTLE_MODEL"]


@pytest.fixture(scope="session")
def antigravity_provider():
    return os.environ["UG_INTEGRATION_ANTIGRAVITY_PROVIDER"]


@pytest.fixture(scope="session")
def antigravity_provider_models():
    # Targets of the Gemini MPS, newest first: `ug configure` pins the first.
    models = os.environ["UG_INTEGRATION_ANTIGRAVITY_PROVIDER_MODELS"].split(",")
    return [model.strip() for model in models if model.strip()]


@pytest.fixture(scope="session")
def codex_provider():
    return os.environ["UG_INTEGRATION_CODEX_PROVIDER"]


@pytest.fixture(scope="session")
def codex_relayed_provider():
    return os.environ["UG_INTEGRATION_CODEX_RELAYED_PROVIDER"]


@pytest.fixture(scope="session")
def codex_access_token():
    # Real Codex access token (ChatGPT Business/Enterprise admin console); the relayed launch needs
    # it to run headless. Missing means the launch would fall back to a browser login, so fail
    # rather than silently pass a degraded run — the suite has no capability skips.
    token = os.environ.get("UG_INTEGRATION_CODEX_ACCESS_TOKEN", "").strip()
    if not token:
        pytest.fail("Set CODEX_ACCESS_TOKEN (a Codex access token) to run the relayed CUJ.")
    return token


@pytest.fixture(scope="session")
def codex_custom_provider():
    return os.environ["UG_INTEGRATION_CODEX_CUSTOM_PROVIDER"]


@pytest.fixture(scope="session")
def codex_custom_provider_model():
    return os.environ["UG_INTEGRATION_CODEX_CUSTOM_PROVIDER_MODEL"]


@pytest.fixture(scope="session")
def codex_provider_model():
    return os.environ["UG_INTEGRATION_CODEX_PROVIDER_MODEL"]


@pytest.fixture(scope="session")
def codex_azure_provider():
    return os.environ["UG_INTEGRATION_CODEX_AZURE_PROVIDER"]


@pytest.fixture(scope="session")
def codex_azure_provider_model():
    return os.environ["UG_INTEGRATION_CODEX_AZURE_PROVIDER_MODEL"]


@pytest.fixture(scope="session")
def codex_foundry_provider():
    return os.environ["UG_INTEGRATION_CODEX_FOUNDRY_PROVIDER"]


@pytest.fixture(scope="session")
def codex_foundry_provider_model():
    return os.environ["UG_INTEGRATION_CODEX_FOUNDRY_PROVIDER_MODEL"]


@pytest.fixture(scope="session")
def parent_schema():
    return os.environ["UG_INTEGRATION_PARENT_SCHEMA"]


@pytest.fixture(scope="session")
def claude_parent_model():
    return os.environ["UG_INTEGRATION_CLAUDE_PARENT_MODEL"]


@pytest.fixture(scope="session")
def codex_parent_model():
    return os.environ["UG_INTEGRATION_CODEX_PARENT_MODEL"]
