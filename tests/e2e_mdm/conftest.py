"""Fixtures for the live MDM E2E suite: a disposable host, an ephemeral standard user,
and redacted failure diagnostics. Opt in with ``UG_MDM_E2E=1`` and
``--confcutdir=tests/e2e_mdm``; the suite provisions and uninstalls real machine-wide
software, so it must never run against a developer's own machine (see README.md)."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

from . import harness
from .harness import Command, ConfigError, E2EConfig, load_config

if os.environ.get(harness.OPT_IN_ENV) != "1":
    raise pytest.UsageError(
        "The MDM E2E suite provisions and uninstalls machine-wide software on the host it "
        f"runs on. Set {harness.OPT_IN_ENV}=1 on a disposable runner (never your own machine) "
        "and run it with --confcutdir=tests/e2e_mdm."
    )

SUITE = Path(__file__).parent
# The newest Host, so the failure hook can dump diagnostics even when the fixture
# itself tears down abnormally. One lane runs one suite serially.
_ACTIVE_HOST: Host | None = None


def pytest_configure(config):
    boundary = config.getoption("confcutdir")
    if boundary is None or Path(boundary).resolve() != SUITE:
        raise pytest.UsageError(
            "Run the MDM E2E suite with --confcutdir=tests/e2e_mdm so the unit-suite plugins "
            "(and their state isolation) cannot load beside host-mutating tests."
        )


def _ps(script: str) -> Command:
    return Command(("powershell.exe", "-NoProfile", "-Command", script))


def _ps_write(path: str, text: str) -> Command:
    """A UTF-8 file write whose content never crosses argv: base64 in, decode out."""
    encoded = base64.b64encode(text.encode()).decode()
    return _ps(
        f"$bytes = [Convert]::FromBase64String('{encoded}'); "
        f"$parent = Split-Path -Parent {harness.ps_single_quote(path)}; "
        "if ($parent -and -not (Test-Path -LiteralPath $parent)) { "
        "New-Item -ItemType Directory -Force -Path $parent | Out-Null }; "
        "[IO.File]::WriteAllBytes("
        f"{harness.ps_single_quote(path)}, $bytes)"
    )


class Host:
    """Runs commands on the disposable host, elevated when needed, and records a
    redacted transcript for failure diagnostics."""

    def __init__(self, config: E2EConfig, artifact_dir: Path):
        self.os = harness.os_name()
        self.config = config
        self.artifact_dir = artifact_dir
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.transcript: list[str] = []

    # -- environment roots for the per-OS path tables -----------------------------------

    @property
    def windows_roots(self) -> dict[str, str]:
        assert self.os == "windows"
        return {
            "system_root": os.environ.get("SystemRoot", r"C:\Windows"),
            "program_files": os.environ.get("ProgramW6432", r"C:\Program Files"),
            "program_data": os.environ.get("ProgramData", r"C:\ProgramData"),
        }

    def managed_paths(self) -> dict[str, str]:
        """The machine-wide UG-owned files this OS keeps (harness path tables)."""
        if self.os == "windows":
            roots = self.windows_roots
            return harness.windows_managed_paths(roots["program_files"], roots["program_data"])
        return harness.managed_paths(self.os)

    def profile_paths(self) -> tuple[str, ...]:
        if self.os == "windows":
            roots = self.windows_roots
            return harness.windows_profile_paths(roots["system_root"], roots["program_files"])
        return harness.SYSTEM_RCS[self.os]

    # -- process execution ---------------------------------------------------------------

    def run(self, command: Command, *, timeout: int = 1800, check: bool = True):
        """Run one harness command, elevated on Unix when the caller is not root.
        Per-call ``env`` rides the process environment; on Windows the provisioning
        scripts read credentials from env (never argv), and on Unix the scripts' own
        positional credential contract is the real fleet interface under test."""
        argv = list(command.argv)
        env = {**os.environ, **command.env}
        if self.os in ("linux", "macos") and os.geteuid() != 0:
            argv = ["sudo", "-n", *argv]
        rendered = Command(tuple(argv), command.env).display(self._secrets())
        self.transcript.append(f"$ {rendered}")
        result = subprocess.run(
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        self.transcript.append(
            f"-> exit {result.returncode}\n"
            f"{harness.artifact_text(result.stdout, self._secrets())}\n"
            f"{harness.artifact_text(result.stderr, self._secrets())}"
        )
        if check and result.returncode != 0:
            raise AssertionError(
                f"command failed ({result.returncode}): {rendered}\n"
                + harness.artifact_text(result.stdout + result.stderr, self._secrets(), limit=4000)
            )
        return result

    def exists(self, path: str) -> bool:
        if self.os == "windows":
            result = self.run(
                _ps(
                    f"if (Test-Path -LiteralPath {harness.ps_single_quote(path)}) {{ exit 0 }} else {{ exit 3 }}"
                ),
                timeout=120,
                check=False,
            )
        else:
            result = self.run(Command(("stat", path)), timeout=120, check=False)
        return result.returncode == 0

    def read_text(self, path: str) -> str | None:
        """A machine-wide file's text (root-owned on Unix needs elevation), or None."""
        if self.os == "windows":
            result = self.run(
                _ps(
                    "try { [IO.File]::ReadAllText("
                    + harness.ps_single_quote(path)
                    + "); exit 0 } catch { exit 3 }"
                ),
                timeout=120,
                check=False,
            )
        else:
            result = self.run(Command(("cat", path)), timeout=120, check=False)
        return result.stdout if result.returncode == 0 else None

    def read_json(self, path: str):
        text = self.read_text(path)
        if text is None:
            return None
        try:
            return json.loads(text)
        except ValueError as error:
            raise AssertionError(f"{path} is not valid JSON: {error}") from error

    def write_text(self, path: str, text: str):
        """Write a file as the administrator. Used only for scenario inputs: the benign
        foreign policy key and the conflicting user-level settings.json."""
        if self.os == "windows":
            self.run(_ps_write(path, text), timeout=120)
            return
        with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as handle:
            handle.write(text)
            temp = handle.name
        try:
            self.run(Command(("mkdir", "-p", str(Path(path).parent))), timeout=120)
            self.run(Command(("cp", temp, path)), timeout=120)
        finally:
            os.unlink(temp)

    def snapshot(self) -> dict[str, str | None]:
        """Every managed and rc/profile file's text, for before/after comparisons."""
        files = {name: self.read_text(path) for name, path in self.managed_paths().items()}
        for index, path in enumerate(self.profile_paths()):
            files[f"profile-{index}"] = self.read_text(path)
        return files

    def _secrets(self):
        return harness.known_secrets(os.environ) | set(self.config.secret_values())

    def dump_failure_artifacts(self, nodeid: str) -> None:
        """A bounded, redacted command transcript plus the managed/profile files. Never
        raises: diagnostics must not mask the failure they describe."""
        try:
            safe = re.sub(r"[^A-Za-z0-9_.-]", "_", nodeid)
            (self.artifact_dir / f"{safe}.transcript.txt").write_text(
                "\n".join(harness.artifact_text(line, self._secrets()) for line in self.transcript),
                encoding="utf-8",
            )
            (self.artifact_dir / f"{safe}.files.json").write_text(
                json.dumps(
                    {
                        name: harness.artifact_text(text or "", self._secrets())
                        for name, text in self.snapshot().items()
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass


class StandardUser:
    """The ephemeral unprivileged local account the launch stages run as. Per-call env
    (including minted tokens) reaches its shell through a private channel the
    administrator controls: a 0600 chowned env file the Unix login shell sources, or an
    ACL-restricted per-run .ps1 that a Limited S4U scheduled task runs on Windows. In
    neither case does a secret cross process argv."""

    def __init__(self, host: Host, name: str, password: str | None):
        self.host = host
        self.name = name
        self.password = password

    def home(self) -> str:
        if self.host.os == "windows":
            return rf"{os.environ.get('SystemDrive', 'C:')}\Users\{self.name}"
        if self.host.os == "macos":
            return f"/Users/{self.name}"
        return f"/home/{self.name}"

    def run(self, command: str, *, env: dict[str, str] | None = None, timeout: int = 600):
        """Run ``command`` in the user's fresh interactive login shell; returns
        (exit code, combined output)."""
        env = env or {}
        if self.host.os == "windows":
            return self._run_windows(command, env, timeout)
        fd, env_path = tempfile.mkstemp(prefix="mdm-e2e-env-", text=True)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(harness.shell_env_file_lines(env))
        try:
            self.host.run(Command(("chown", self.name, env_path)), timeout=120)
            self.host.run(Command(("chmod", "600", env_path)), timeout=120)
            result = self.host.run(
                harness.standard_user_shell_command(self.host.os, self.name, env_path, command),
                timeout=timeout,
                check=False,
            )
            return result.returncode, result.stdout + result.stderr
        finally:
            os.unlink(env_path)

    def _run_windows(self, command: str, env: dict[str, str], timeout: int):
        run_id = uuid.uuid4().hex[:12]
        scratch = Path(self.home()) / f"mdm-e2e-scratch-{run_id}"
        task = f"UnityGateway-MDM-E2E-{run_id}"
        script_path = scratch / "run.ps1"
        result_path = scratch / "result.txt"
        # ACL-restricted scratch: SYSTEM, Administrators and the test user only.
        self.host.run(
            _ps(
                "New-Item -ItemType Directory -Force -Path "
                f"{harness.ps_single_quote(str(scratch))} | Out-Null; "
                f"& icacls.exe {harness.ps_single_quote(str(scratch))} /inheritance:r /grant:r "
                "'*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' "
                f"{harness.ps_single_quote(self.name + ':(OI)(CI)F')} | Out-Null"
            ),
            timeout=120,
        )
        try:
            body = harness.windows_standard_user_script(
                env, self.host.config.windows_shell, command, str(result_path)
            )
            self.host.run(_ps_write(str(script_path), body), timeout=120)
            self.host.run(
                harness.windows_scheduled_task_register_command(task, str(script_path), self.name),
                timeout=120,
            )
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                state = self.host.run(
                    harness.windows_scheduled_task_result_command(task),
                    timeout=120,
                    check=False,
                )
                # 267009: still running; 267011: registered but not started yet.
                if (
                    "Ready" in state.stdout
                    and "267009" not in state.stdout
                    and "267011" not in (state.stdout)
                ):
                    text = self.host.read_text(str(result_path))
                    if text is not None:
                        lines = text.splitlines()
                        code = int(lines[0]) if lines and lines[0].lstrip("-").isdigit() else -1
                        return code, "\n".join(lines[1:])
                time.sleep(2)
            raise AssertionError(f"standard-user task {task} did not finish in {timeout}s")
        finally:
            self.host.run(
                harness.windows_scheduled_task_delete_command(task), timeout=120, check=False
            )
            self.host.run(
                _ps(
                    "Remove-Item -Recurse -Force -LiteralPath "
                    f"{harness.ps_single_quote(str(scratch))} -ErrorAction SilentlyContinue"
                ),
                timeout=120,
                check=False,
            )


def mint_caller_bearer(config: E2EConfig) -> str:
    """Mint the unprivileged caller's short-lived M2M token with the inference-capable
    scope the integration runner uses (`all-apis`; a read-only scope such as
    `ai-gateway:read` would reject inference). Minting failures fail the run."""
    import urllib.parse
    import urllib.request

    assert config.caller_client_id and config.caller_client_secret
    basic = base64.b64encode(
        f"{config.caller_client_id}:{config.caller_client_secret}".encode()
    ).decode()
    body = urllib.parse.urlencode(
        {"grant_type": "client_credentials", "scope": harness.M2M_SCOPE}
    ).encode()
    request = urllib.request.Request(
        f"{config.workspace.rstrip('/')}/oidc/v1/token",
        data=body,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            token = json.load(response).get("access_token")
    except Exception as exc:  # noqa: BLE001 - report without echoing credentials
        raise AssertionError(
            f"Could not mint the caller M2M token ({type(exc).__name__}); check the "
            "caller service principal's client credentials."
        ) from exc
    if not token:
        raise AssertionError("The token endpoint returned no access_token.")
    harness.remember_secret(token)
    return token


@pytest.fixture(scope="session")
def mdm_config() -> E2EConfig:
    try:
        config = load_config(os.environ)
    except ConfigError as error:
        raise pytest.UsageError(str(error)) from error
    harness.remember_secret(config.provision_client_secret)
    harness.remember_secret(config.caller_client_secret)
    harness.remember_secret(config.caller_bearer)
    return config


@pytest.fixture(scope="session")
def host(mdm_config) -> Host:
    """The disposable host under test; provisioning runs for real against it."""
    if sys.platform != "win32" and os.geteuid() != 0:
        probe = subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=10, check=False)
        if probe.returncode != 0:
            pytest.skip("This lane needs passwordless sudo to provision machine-wide files.")
    artifact_dir = Path(mdm_config.artifact_dir)
    instance = Host(mdm_config, artifact_dir)
    globals()["_ACTIVE_HOST"] = instance
    return instance


@pytest.fixture()
def standard_user(host):
    """An ephemeral unprivileged local account, deleted with its home afterwards."""
    name = f"mdm-e2e-{uuid.uuid4().hex[:8]}"
    password = None if host.os == "linux" else f"Md!{uuid.uuid4().hex}"
    harness.remember_secret(password)
    host.run(harness.create_standard_user_command(host.os, name, password), timeout=300)
    try:
        yield StandardUser(host, name, password)
    finally:
        host.run(harness.delete_standard_user_command(host.os, name), timeout=300, check=False)


@pytest.fixture()
def lifecycle():
    """Ordered stage gate: ``mark('launched')`` records a completed stage;
    ``require('launched')`` fails when it did not, keeping stage order honest."""

    reached: set[str] = set()

    class _Lifecycle:
        def mark(self, stage: str) -> None:
            reached.add(stage)

        def require(self, stage: str) -> None:
            assert stage in reached, f"stage '{stage}' did not complete first"

    return _Lifecycle()


_DUMPED: set[str] = set()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.failed and item.nodeid not in _DUMPED:
        active = globals()["_ACTIVE_HOST"]
        if active is not None:
            _DUMPED.add(item.nodeid)
            active.dump_failure_artifacts(item.nodeid)
