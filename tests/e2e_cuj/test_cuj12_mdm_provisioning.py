"""Live E2E for Linux MDM provisioning: run the real provision script as root, then use ug as a developer."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.integration.utils.evidence import assert_completed_task_model, fresh_id

from .base import BaseCujTest, bearer, make_workspace_client
from .helpers.constants import CODEX, CodingAgent
from .helpers.evidence import assert_claude_headless_model
from .helpers.session import UserSession
from .helpers.workspace import Workspace

CUJ_NAME = "CUJ 12 · MDM provisioning"

pytestmark = [pytest.mark.managed, pytest.mark.workspace_isolated]

WORKSPACE_URL = "https://dbc-d53cee05-369b.cloud.databricks.com"

ADMIN_CLIENT_ID_ENV = "MDM_E2E_PROVISION_CLIENT_ID"
ADMIN_CLIENT_SECRET_ENV = "MDM_E2E_PROVISION_CLIENT_SECRET"
DEV_CLIENT_ID_ENV = "MDM_E2E_CALLER_CLIENT_ID"
DEV_CLIENT_SECRET_ENV = "MDM_E2E_CALLER_CLIENT_SECRET"

PROVISION_SCRIPT = Path(__file__).resolve().parents[2] / "scripts/mdm/linux-provision.sh"
UG_REF_ENV = "UG_REF"
DEV_USER = "ug-cuj-dev"
DEV_HOME = Path("/home") / DEV_USER
AGENTS_STATE_PATH = Path("/etc/unitygateway/agents-state.json")
WORKSPACE_POLICY_PATH = Path("/etc/unitygateway/managed-settings.json")
CLAUDE_MANAGED_SETTINGS_PATH = Path("/etc/claude-code/managed-settings.json")
CODEX_REQUIREMENTS_PATH = Path("/etc/codex/requirements.toml")
MACHINE_PATHS = (
    WORKSPACE_POLICY_PATH,
    AGENTS_STATE_PATH,
    CLAUDE_MANAGED_SETTINGS_PATH,
    CODEX_REQUIREMENTS_PATH,
)
SHELL_RC_PATHS = ("/etc/bash.bashrc", "/etc/bashrc")
PROMPT_DIRECTORY = DEV_HOME / "cuj12"


def _sudo() -> Path:
    sudo = shutil.which("sudo")
    assert sudo, "CUJ12 needs sudo on the runner."
    return Path(sudo)


def _as_developer(session: UserSession, *argv: str, timeout: int = 240, ok: bool = True):
    """Run argv as the non-admin developer; only the short-lived bearer is forwarded."""
    return session.run(
        "-n",
        "-u",
        DEV_USER,
        "--preserve-env=DATABRICKS_BEARER",
        "-H",
        "--",
        *argv,
        binary=_sudo(),
        timeout=timeout,
        ok=ok,
    )


def _developer_shell(session: UserSession, script: str, *, timeout: int = 240, ok: bool = True):
    """A login, interactive bash for the developer, where the system rc aliases load."""
    return _as_developer(session, "/bin/bash", "-lic", script, timeout=timeout, ok=ok)


def _json(path: Path) -> dict:
    assert path.is_file(), f"Missing {path}"
    return json.loads(path.read_text(encoding="utf-8"))


def _parse_json_line(line: str):
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        return None


def _lower_headers(headers: dict | None) -> dict[str, str]:
    return {key.lower(): value for key, value in (headers or {}).items()}


def _model_shape(agent_config: dict) -> tuple:
    models = agent_config.get("models") or {}
    return (
        tuple(models.get("model_services") or models.get("sources") or []),
        json.dumps(agent_config.get("default_models") or {}, sort_keys=True),
    )


def _machine_snapshot() -> dict[str, str | None]:
    return {
        str(path): path.read_text(encoding="utf-8") if path.is_file() else None
        for path in MACHINE_PATHS
    }


class TestCujMdmProvisioning(BaseCujTest):
    WORKSPACE_URL = WORKSPACE_URL
    CLIENT_ID_ENV = ADMIN_CLIENT_ID_ENV
    CLIENT_SECRET_ENV = ADMIN_CLIENT_SECRET_ENV

    @pytest.fixture(scope="class")
    @classmethod
    def mdm(cls, tmp_path_factory):
        """Provision as root with the admin SP, then create the non-admin developer."""
        assert os.name == "posix", "CUJ12 provisions a Linux runner"
        ref = os.environ.get(UG_REF_ENV, "").strip()
        assert re.fullmatch(r"[0-9a-f]{40}", ref), (
            f"Set {UG_REF_ENV} to the 40-character commit under test; the script installs ug from it."
        )
        assert not any(path.exists() for path in MACHINE_PATHS), (
            "Existing machine-wide Unity Gateway files; use a clean disposable runner. Nothing was changed."
        )
        assert subprocess.run(["id", DEV_USER], capture_output=True).returncode != 0, (
            f"User {DEV_USER} already exists. Nothing was changed."
        )

        admin_id = os.environ.get(ADMIN_CLIENT_ID_ENV, "")
        admin_secret = os.environ.get(ADMIN_CLIENT_SECRET_ENV, "")
        dev_client = make_workspace_client(
            cls.WORKSPACE_URL, DEV_CLIENT_ID_ENV, DEV_CLIENT_SECRET_ENV
        )
        root = tmp_path_factory.mktemp("mdm")
        artifacts = root / "artifacts"
        print(f"CUJ artifacts: {artifacts}")
        session = UserSession(root, _sudo(), artifacts, bearer(dev_client))
        sudo = str(_sudo())

        def redact(text: str | bytes | None) -> str:
            if text is None:
                return ""
            if isinstance(text, bytes):
                text = text.decode("utf-8", errors="replace")
            return text.replace(admin_secret, "<redacted>") if admin_secret else text

        try:
            # The script's interface takes the SP secret as an argument; it is redacted from the record.
            try:
                provision = subprocess.run(
                    [
                        sudo,
                        "-n",
                        "env",
                        f"UG_REF={ref}",
                        "/bin/bash",
                        str(PROVISION_SCRIPT),
                        "_",
                        "_",
                        "_",
                        cls.WORKSPACE_URL,
                        admin_id,
                        admin_secret,
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=1500,
                    check=False,
                )
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
                session.record(
                    "provision.json",
                    {
                        "returncode": getattr(exc, "returncode", None),
                        "stdout": redact(exc.stdout),
                        "stderr": redact(exc.stderr),
                    },
                )
                if isinstance(exc, subprocess.TimeoutExpired):
                    message = "MDM provisioning exceeded its 1500-second timeout."
                else:
                    message = "MDM provisioning subprocess failed."
                pytest.fail(message, pytrace=False)

            session.record(
                "provision.json",
                {
                    "returncode": provision.returncode,
                    "stdout": redact(provision.stdout),
                    "stderr": redact(provision.stderr),
                },
            )
            assert provision.returncode == 0, redact(provision.stderr[-4000:])

            subprocess.run(
                [sudo, "-n", "useradd", "--create-home", "--shell", "/bin/bash", DEV_USER],
                check=True,
                timeout=60,
            )
            subprocess.run(
                [sudo, "-n", "-u", DEV_USER, "mkdir", "-p", str(PROMPT_DIRECTORY)],
                check=True,
                timeout=60,
            )
            yield session, _machine_snapshot()
        finally:
            subprocess.run([sudo, "-n", "userdel", "-r", DEV_USER], check=False, timeout=120)

    @pytest.fixture(scope="class")
    @classmethod
    def published(cls, mdm):
        return Workspace(cls.workspace).config()

    def test_provision_writes_machine_wide_policy_and_mdm_mark(self, mdm, published):
        """The script installs the published policy, the MDM mark, and the managed agent settings."""
        session, _ = mdm
        policy = _json(WORKSPACE_POLICY_PATH)
        assert policy.get("mdm_os") == "Linux", policy

        config = policy["config"]
        assert config["default_agent"] == CodingAgent.CLAUDE_CODE, config
        agents = Workspace.agent_configs(config)
        assert set(agents) == {CodingAgent.CLAUDE_CODE, CodingAgent.CODEX}, agents.keys()

        published_agents = Workspace.agent_configs(published)
        for agent in (CodingAgent.CLAUDE_CODE, CodingAgent.CODEX):
            assert _model_shape(agents[agent]) == _model_shape(published_agents[agent]), agent

        settings = _json(CLAUDE_MANAGED_SETTINGS_PATH)
        env = settings.get("env") or {}
        assert "ANTHROPIC_MODEL" not in env, env
        headers = dict(
            line.split(":", 1)
            for line in env.get("ANTHROPIC_CUSTOM_HEADERS", "").splitlines()
            if ":" in line
        )
        assert "mdm" in _lower_headers(headers).get("user-agent", ""), headers

        assert AGENTS_STATE_PATH.is_file(), "A managed run must leave its marker file"
        assert CODEX_REQUIREMENTS_PATH.is_file(), CODEX_REQUIREMENTS_PATH

        for rc in SHELL_RC_PATHS:
            path = Path(rc)
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                if "# BEGIN unity-gateway" in text:
                    block = text.split("# BEGIN unity-gateway", 1)[1].split(
                        "# END unity-gateway", 1
                    )[0]
                    assert "alias claude='UG_SKIP_OS_SETTINGS=1 ug claude'" in block, block
                    assert "alias codex='UG_SKIP_OS_SETTINGS=1 ug codex'" in block, block
                    return
        pytest.fail("No system rc file carries the unity-gateway alias block")

    def test_developer_is_not_an_admin(self, mdm):
        """The developer has no sudo rights and cannot modify the machine-wide files."""
        session, _ = mdm
        groups = subprocess.run(
            ["id", "-nG", DEV_USER], capture_output=True, text=True, check=True
        ).stdout.split()
        assert not {"sudo", "admin", "wheel", "root"} & set(groups), groups

        assert _as_developer(session, "sudo", "-n", "true", ok=False).returncode != 0
        for path in MACHINE_PATHS:
            write = _as_developer(
                session,
                "/bin/sh",
                "-c",
                f"echo x >> {shlex.quote(str(path))}",
                ok=False,
            )
            assert write.returncode != 0, (path, write.stderr)
        assert (
            _as_developer(
                session, "/bin/sh", "-c", "touch /etc/unitygateway/x", ok=False
            ).returncode
            != 0
        )

    def test_login_shell_aliases_launch_the_machine_ug(self, mdm):
        """`claude` and `codex` in a developer's login shell launch the MDM-installed ug."""
        session, _ = mdm
        result = _developer_shell(
            session,
            "alias claude; alias codex; command -v ug; type -P claude; type -P codex",
        )
        out = result.stdout
        assert "UG_SKIP_OS_SETTINGS=1 ug claude" in out, out
        assert "UG_SKIP_OS_SETTINGS=1 ug codex" in out, out
        assert "/usr/local/bin/ug" in out, out
        assert "/usr/local/bin/claude" in out, out
        assert "/usr/local/bin/codex" in out, out

    def test_status_reports_the_published_machine_source(self, mdm):
        """`ug status` as the developer reports machine-wide settings from the published configuration."""
        session, _ = mdm
        result = _developer_shell(session, "ug status")
        normalized = " ".join(result.stdout.split())
        assert re.search(
            r"Machine-wide settings:\s+From the published agent configuration", normalized
        ), result.stdout

    def _write_developer_file(self, session: UserSession, value: str) -> Path:
        path = PROMPT_DIRECTORY / "input.txt"
        subprocess.run(
            [str(_sudo()), "-n", "-u", DEV_USER, "tee", str(path)],
            input=value + "\n",
            text=True,
            capture_output=True,
            check=True,
            timeout=60,
        )
        return path

    @pytest.mark.claude
    def test_claude_headless_inference_uses_published_default(self, mdm, published):
        session, before = mdm
        value = fresh_id()[:6]
        path = self._write_developer_file(session, value)
        expected = Workspace.agent_configs(published)[CodingAgent.CLAUDE_CODE]["default_models"][
            "default_model"
        ]
        prompt = f"Use the Read tool to read {path}. Reply with only its contents."
        result = _developer_shell(
            session,
            f"claude -p {shlex.quote(prompt)} --output-format json --allowedTools Read",
        )
        assert_claude_headless_model(result, expected)
        final = [
            payload
            for payload in map(_parse_json_line, result.stdout.splitlines())
            if isinstance(payload, dict) and payload.get("type") == "result"
        ][-1]
        assert value in final["result"], final
        assert _machine_snapshot() == before

    @pytest.mark.codex
    def test_codex_headless_inference_uses_published_default(self, mdm, published, tmp_path):
        session, before = mdm
        value = fresh_id()[:6]
        path = self._write_developer_file(session, value)
        expected = Workspace.agent_configs(published)[CodingAgent.CODEX]["default_models"][
            "default_model"
        ]
        prompt = f"Read the file {path} using a tool. Reply with only its contents."
        result = _developer_shell(
            session,
            f"cd {shlex.quote(str(PROMPT_DIRECTORY))} && "
            f"codex exec --skip-git-repo-check --json {shlex.quote(prompt)}",
            ok=False,
        )
        if result.returncode != 0:
            diagnostics = _developer_shell(
                session,
                f"cd {shlex.quote(str(PROMPT_DIRECTORY))} && "
                "printf 'cwd=%s\\n' \"$PWD\"; id; "
                "namei -l /usr/local/bin/ug; "
                "ug_path=$(readlink -f /usr/local/bin/ug); "
                'printf \'ug_path=%s\\n\' "$ug_path"; namei -l "$ug_path"; '
                "python_path=$(sed -n '1s/^#!//p' \"$ug_path\"); "
                'printf \'python_path=%s\\n\' "$python_path"; namei -l "$python_path"',
                ok=False,
            )
            pytest.fail(
                "Codex failed from the developer-owned working directory.\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}\n"
                "Developer-user executable diagnostics:\n"
                f"{diagnostics.stdout}\n{diagnostics.stderr}"
            )
        assert value in result.stdout, result.stdout

        # Copy the developer's native session transcripts (root reads them) for the model evidence helper.
        archive = tmp_path / "developer-sessions.tar"
        subprocess.run(
            [
                str(_sudo()),
                "-n",
                "tar",
                "-C",
                str(DEV_HOME),
                "--ignore-failed-read",
                "-cf",
                str(archive),
                ".codex/sessions",
                ".claude/projects",
            ],
            check=True,
            timeout=120,
        )
        subprocess.run(
            ["tar", "-xf", str(archive), "-C", str(session.home)], check=True, timeout=120
        )
        assert_completed_task_model(session, CODEX, value, expected)
        assert _machine_snapshot() == before
