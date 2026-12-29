"""Install a reproducible ug/agent combination and run black-box integration tests.

Uses fresh virtualenvs and an isolated npm prefix, never the checkout's uv.lock
or the developer's installed agents. Only the live workspace is shared with e2e.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from pathlib import Path

if __package__:
    from scripts.ci_http_retry import is_transient_transport as _is_transient_transport
    from scripts.ci_index_probe import capture as capture_index_connection
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from ci_http_retry import is_transient_transport as _is_transient_transport
        from ci_index_probe import capture as capture_index_connection
    finally:
        sys.path.pop(0)


ROOT = Path(__file__).resolve().parents[1]
AGENT_PACKAGES = {
    "claude": "@anthropic-ai/claude-code",
    "codex": "@openai/codex",
    "opencode": "opencode-ai",
    "copilot": "@github/copilot",
}
# Agents not published on npm: installed from a pinned native build (see install_native_agent).
NATIVE_AGENT_BINARIES = {"antigravity": "agy", "vscode": "code"}
# Antigravity CLI release archives, keyed by (sys.platform, machine); `{build}` is
# `<version>-<build id>`, e.g. 1.5.4-5037094733742080 (the path in Google's release manifest).
ANTIGRAVITY_RELEASE_URL = (
    "https://storage.googleapis.com/antigravity-public/antigravity-cli/{build}/{path}"
)
ANTIGRAVITY_ARCHIVES = {
    ("linux", "x86_64"): "linux-x64/cli_linux_x64.tar.gz",
    ("linux", "aarch64"): "linux-arm/cli_linux_arm64.tar.gz",
    ("darwin", "arm64"): "darwin-arm/cli_mac_arm64.tar.gz",
    ("darwin", "x86_64"): "darwin-x64/cli_mac_x64.tar.gz",
}
# Expected SHA-512 of each pinned archive, copied from Google's release manifests
# (`<updater>/manifests/<platform>.json`). A build without an entry needs --antigravity-sha512.
ANTIGRAVITY_SHA512 = {
    (
        "1.6.4-4620199824064512",
        "linux-x64/cli_linux_x64.tar.gz",
    ): "ec5844c3130cd78b9ccdb10ec9bf6f6ec960933b4cc3efe7c23c6a80b4635591d2a4b3cc9d8e25c5afe0b60adddca3452cbea67112bade42f09240ad5e1d3272",
    (
        "1.5.4-5037094733742080",
        "linux-x64/cli_linux_x64.tar.gz",
    ): "1431a409ef7c7bce23f4abf03f988afab728ba87d91d24ed7db0d5eea3ab71a4b590bf0bf2c79cec84f79b32b674ea38df0417356ce8d5d4f698cd62ea9ee6be",
    (
        "1.4.9-4962164969177088",
        "linux-arm/cli_linux_arm64.tar.gz",
    ): "a703d10ea96d20d35c2ab6a056ce07ac196fac215cdf1ac3a8750a519fa42c3ac1bc4ac8776c98c94e0a816b6b37beaf0e5d98d30eed3e60a90d18ac9a060130",
    (
        "1.4.9-4962164969177088",
        "darwin-arm/cli_mac_arm64.tar.gz",
    ): "d7d83634b0c236659ee530f448e9aa1c5dc00a010631edd72bf11a920006892b319be7e51c8defae226f204660544e4d915bb5e733f1ceb50c065f4cbe45d3d0",
    (
        "1.4.9-4962164969177088",
        "darwin-x64/cli_mac_x64.tar.gz",
    ): "cd4df27844a6585da9af155fef02b344deb18213910cff27ddb7ea54411358318a50901a3d348997f67744c31e64fdda7ead3ab48e2c66fc10510b4d8ae9843f",
}
# VS Code archives from its update service, keyed by (sys.platform, machine). The archive bundles
# Copilot Chat, so pinning VS Code also pins Copilot Chat.
VSCODE_RELEASE_URL = "https://update.code.visualstudio.com/{version}/{platform}/stable"
VSCODE_ARCHIVES = {("linux", "x86_64"): "linux-x64", ("win32", "amd64"): "win32-x64-archive"}
# Expected SHA-256 of each pinned archive: `sha256hash` from the update service's
# `/api/versions/<version>/<platform>/stable`. A version without an entry needs --vscode-sha256.
VSCODE_SHA256 = {
    ("1.147.0", "linux-x64"): "6fd8b14600f2a8ddb8b4833d8bf288f3dc4c34b2878d2c6c3fec7e16c81023bc",
    (
        "1.147.0",
        "win32-x64-archive",
    ): "42d65f18009959964d7cff8ca6f33149a195d52c08622821c8c681a08469c26e",
    ("1.148.0", "linux-x64"): "7acdaf01a1d7a27c55828156ec3fdbe75b8e0809070fecd10de022c4982a0f16",
    (
        "1.148.0",
        "win32-x64-archive",
    ): "56ee0e1f9bd36c55c84bfc435971c9a95802a80197f7cc13c009bf686187abc7",
}
ALL_AGENTS = (*AGENT_PACKAGES, *NATIVE_AGENT_BINARIES)
WINDOWS_PATHEXT = ".COM;.EXE;.BAT;.CMD"
# Claude exports no spans on Windows, where ug writes no machine-wide Claude settings.
WINDOWS_UNSUPPORTED_MODULES = {
    "test_ug_claude_tracing.py",
    # Uses sudo and the Linux/macOS OS-managed settings paths.
    "test_ug_configure_scope.py",
}
# Drive an installed desktop app (the ChatGPT app, or the GitHub Copilot app they install), so they
# run only with --desktop-app (the desktop CI jobs).
DESKTOP_APP_MODULES = {
    "test_ug_codex_desktop_macos.py",
    "test_ug_codex_desktop_windows.py",
    "test_ug_copilot_app.py",
}
WINDOWS_UNSUPPORTED_NODES = {
    # Seeds machine-wide managed settings, which ug has no Windows path for.
    "test_ug_configure_claude_lifecycle.py::test_unmanaged_claude_preserves_preexisting_family_defaults",
    # Codex's Windows sandbox can't read ug's owner-only session-env dir yet.
    "test_ug_smart_routing_hooks.py::test_smart_router_skill_turns_codex_subagent_routing_off",
    "test_ug_smart_routing_hooks.py::test_smart_router_skill_turns_codex_subagent_routing_back_on",
}
HEADLESS_TEST_NODES = {
    "claude": "test_ug_claude_headless.py::test_ug_claude_headless_prompt_argument",
    "codex": "test_ug_codex_headless.py::test_ug_codex_headless_prompt_argument",
    "opencode": "test_ug_opencode_headless.py::test_ug_opencode_headless_prompt_argument",
    "copilot": "test_ug_copilot_headless.py::test_ug_copilot_headless_completes_file_task",
    "antigravity": "test_ug_antigravity_headless.py::test_ug_antigravity_headless_completes_file_task",
}


def agent_version_output(agent: str, output: str) -> str:
    """The agent's ``--version`` text, normalized for exact-version matching."""
    if agent == "copilot":
        # "GitHub Copilot CLI 1.0.91." plus an update hint on later lines.
        return output.splitlines()[0].removesuffix(".") if output else output
    if agent == "vscode":
        # "1.144.0", then the commit and the architecture on later lines.
        return output.splitlines()[0] if output else output
    return output


def copilot_app_login_values(raw: str) -> list[str]:
    """The GitHub Copilot app login's token and account names, redacted like the login itself."""
    try:
        login = json.loads(raw) if raw else None
    except ValueError:
        return []
    if not isinstance(login, dict):
        return []
    return [str(login[key]) for key in ("token", "login", "account_id") if login.get(key)]


def redact_secrets(value: str, secrets: Iterable[str]) -> str:
    for secret in sorted({secret for secret in secrets if secret}, key=len, reverse=True):
        value = value.replace(secret, "<redacted>")
    return value


def managed_policy_paths(
    agents: Iterable[str],
    environment: Mapping[str, str] | None = None,
    *,
    platform_name: str | None = None,
    system_platform: str | None = None,
) -> tuple[Path, ...]:
    """Return machine-wide agent settings that can change a live test."""
    environment = os.environ if environment is None else environment
    platform_name = os.name if platform_name is None else platform_name
    system_platform = sys.platform if system_platform is None else system_platform
    selected = set(agents)
    paths: list[Path] = []
    if platform_name == "nt":
        program_data = environment.get("PROGRAMDATA", "").strip()
        if not program_data:
            raise RuntimeError(
                "Cannot verify Unity Gateway workspace policy because PROGRAMDATA is unavailable."
            )
        # Unity Gateway's installed workspace policy affects every agent.
        paths.append(Path(program_data) / "UnityGateway" / "managed-settings.json")
        if "codex" in selected:
            codex_system = Path(program_data) / "OpenAI" / "Codex"
            paths.extend([codex_system / "requirements.toml", codex_system / "config.toml"])
        if "claude" in selected:
            program_files = environment.get("PROGRAMFILES", "").strip()
            if not program_files:
                raise RuntimeError(
                    "Cannot verify Claude managed settings because PROGRAMFILES is unavailable."
                )
            paths.append(Path(program_files) / "ClaudeCode" / "managed-settings.json")
    elif platform_name == "posix":
        # Unity Gateway's installed workspace policy affects every agent.
        paths.append(Path("/etc/unitygateway/managed-settings.json"))
        if "codex" in selected:
            paths.extend(
                [Path("/etc/codex/managed_config.toml"), Path("/etc/codex/requirements.toml")]
            )
        if "claude" in selected:
            paths.append(
                Path(
                    "/Library/Application Support/ClaudeCode/managed-settings.json"
                    if system_platform == "darwin"
                    else "/etc/claude-code/managed-settings.json"
                )
            )
    return tuple(paths)


def present_policy_paths(paths: Iterable[Path]) -> list[str]:
    """Find policy files, failing closed when a path cannot be inspected."""
    present = []
    for path in paths:
        try:
            path.stat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise RuntimeError(
                f"Cannot inspect machine-wide agent settings at {path}: {exc}"
            ) from exc
        present.append(str(path))
    return present


def integration_test_targets(
    suite: Path,
    agents: Iterable[str],
    *,
    platform_name: str,
    desktop_app: bool,
    installation_only: bool,
    headless_only: bool,
) -> list[str]:
    if headless_only:
        targets = []
        for agent in agents:
            module, test = HEADLESS_TEST_NODES[agent].split("::", 1)
            targets.append(f"{suite / module}::{test}")
        return targets
    if platform_name == "nt" and installation_only:
        return [str(suite / "test_installation.py")]
    if platform_name == "nt":
        excluded = WINDOWS_UNSUPPORTED_MODULES | (set() if desktop_app else DESKTOP_APP_MODULES)
        modules = [
            str(module) for module in sorted(suite.glob("test_*.py")) if module.name not in excluded
        ]
        # pytest matches --deselect against node IDs relative to the suite's pytest.ini.
        deselected = [f"--deselect={node}" for node in sorted(WINDOWS_UNSUPPORTED_NODES)]
        return [*modules, *deselected]
    if not desktop_app:
        return [str(suite), *(f"--ignore={suite / name}" for name in sorted(DESKTOP_APP_MODULES))]
    return [str(suite)]


def selected_test_ids(tests_file: Path, suite: Path) -> list[str]:
    """Absolute pytest targets for the repo-relative node ids in `tests_file`.

    The Scheduled Flaky Test Runs workflow routes each quarantined id to the lane whose
    marker set selects it, then runs exactly that id there. Ids outside the suite or a
    missing/corrupt file raise, so a stale row fails the lane loudly instead of passing
    having run nothing."""
    try:
        lines = tests_file.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise RuntimeError(f"Cannot read the selected tests file {tests_file}: {exc}") from None
    targets = []
    for line in filter(None, (line.strip() for line in lines)):
        path, separator, node = line.partition("::")
        absolute = (ROOT / path).resolve()
        if suite.resolve() not in absolute.parents or not separator:
            raise RuntimeError(f"Selected test is outside {suite}: {line}")
        targets.append(f"{absolute}::{node}" if node else str(absolute))
    if not targets:
        raise RuntimeError(f"No tests selected in {tests_file}.")
    return targets


def process_group_options() -> dict:
    if os.name == "posix":
        return {"start_new_session": True}
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    raise RuntimeError(f"Unsupported process platform: {os.name}")


def venv_executable(environment: Path, name: str) -> Path:
    if os.name == "nt":
        return environment / "Scripts" / f"{name}.exe"
    return environment / "bin" / name


def npm_executable(bin_dir: Path, name: str) -> Path:
    return bin_dir / (f"{name}.cmd" if os.name == "nt" else name)


def _oauth_error_name(error: urllib.error.HTTPError) -> str:
    # OAuth descriptions and unknown error strings can contain credentials.
    try:
        body = json.loads(error.read(4096))
    except (ValueError, OSError, http.client.IncompleteRead):
        return ""
    if not isinstance(body, dict):
        return ""
    name = body.get("error")
    known_errors = {
        "invalid_request",
        "invalid_client",
        "invalid_grant",
        "unauthorized_client",
        "unsupported_grant_type",
        "invalid_scope",
        "access_denied",
        "server_error",
        "temporarily_unavailable",
    }
    return name if isinstance(name, str) and name in known_errors else ""


def mint_m2m_token(workspace: str, client_id: str, client_secret: str) -> str:
    """Mint a short-lived workspace token for a service principal via OAuth client credentials.

    Managed-workspace M2M tokens expire hourly, so the runner mints them from client credentials
    rather than storing long-lived bearers for the base or Claude defaults workspaces.
    """
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    body = urllib.parse.urlencode(
        {"grant_type": "client_credentials", "scope": "all-apis"}
    ).encode()
    request = urllib.request.Request(
        f"{workspace.rstrip('/')}/oidc/v1/token",
        data=body,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    endpoint = urllib.parse.urlsplit(request.full_url)
    host = endpoint.hostname or "unknown"
    if not re.fullmatch(r"[A-Za-z0-9.:-]+", host):
        host = "unknown"
    if ":" in host:
        host = f"[{host}]"
    try:
        port = endpoint.port
    except ValueError:
        port = None
    if port is not None:
        host = f"{host}:{port}"
    if endpoint.scheme in ("http", "https"):
        host = f"{endpoint.scheme}://{host}"
    if endpoint.path == "/oidc/v1/token":
        host += endpoint.path
    host = redact_secrets(host, (client_id, client_secret, basic))
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 (https workspace URL)
                token = json.load(response).get("access_token", "")
            break
        except urllib.error.HTTPError as exc:
            retry = exc.code in (502, 503, 504)
            detail = f"HTTPError (HTTP {exc.code})"
            if not retry or attempt == 3:
                name = _oauth_error_name(exc)
                if name:
                    detail += f"; OAuth {name}"
            exc.close()
        except (
            urllib.error.URLError,
            OSError,
            http.client.IncompleteRead,
        ) as exc:
            retry = _is_transient_transport(exc)
            if isinstance(exc, urllib.error.URLError):
                detail = f"URLError ({type(exc.reason).__name__})"
            else:
                detail = type(exc).__name__
        if not retry or attempt == 3:
            message = (
                f"Service-principal OAuth token request to {host} failed "
                f"after {attempt} attempt(s): {detail}"
            )
            raise RuntimeError(redact_secrets(message, (client_id, client_secret, basic))) from None
        time.sleep(2 * attempt)
    if not token:
        raise RuntimeError("Service-principal client credentials returned no access token.")
    return token


@contextlib.contextmanager
def managed_process(command, *, interrupt=False, **kwargs):
    """Bound child lifetimes, including descendants that outlive their parent."""
    proc = subprocess.Popen(command, **process_group_options(), **kwargs)  # noqa: TID251 - runs before UG is installed
    try:
        yield proc
    finally:
        if os.name == "posix":
            # Give pytest a KeyboardInterrupt so its fixtures can clean up the
            # separate process groups used by agent commands before pytest exits.
            first_signal = signal.SIGINT if interrupt else signal.SIGTERM
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, first_signal)
            try:
                proc.wait(timeout=15 if interrupt else 5)
            except subprocess.TimeoutExpired:
                pass
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
        elif os.name == "nt":
            if proc.poll() is None and interrupt:
                # CREATE_NEW_PROCESS_GROUP lets pytest and its children receive
                # Ctrl+Break and unwind fixtures before forced tree cleanup.
                with contextlib.suppress(OSError):
                    proc.send_signal(signal.CTRL_BREAK_EVENT)
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is None:
                # taskkill /T handles descendants; proc.kill() only handles the
                # direct child on Windows.
                subprocess.run(  # noqa: TID251 - runner cannot import UG
                    [shutil.which("taskkill") or "taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            proc.wait(timeout=5)


def collect_version_snapshot(command: list[str], *, timeout: float = 5) -> dict:
    try:
        result = subprocess.run(  # noqa: TID251 - runner cannot import UG
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=True,
        )
        snapshot = json.loads(result.stdout)
        return {"status": "captured", **snapshot}
    except subprocess.TimeoutExpired:
        return {"status": "timeout"}
    except Exception as exc:
        return {"status": "unavailable", "error_type": type(exc).__name__}


def version_timeout_snapshot(pid: int) -> dict:
    """Record bounded process metadata without command lines or process output."""
    if os.name != "nt":
        return {"status": "unsupported-platform"}
    script = """
$ErrorActionPreference = 'Stop'
$all = @(Get-CimInstance Win32_Process -Property ProcessId,ParentProcessId,Name,KernelModeTime,UserModeTime)
$ids = @($ROOT_PID); $found = @()
for ($i = 0; $i -lt 16 -and $ids.Count -gt 0 -and $found.Count -lt 64; $i++) {
  $level = @($all | Where-Object { $_.ProcessId -in $ids } | Select-Object -First (64 - $found.Count))
  $found += $level
  $ids = @($all | Where-Object { $_.ParentProcessId -in $ids } | ForEach-Object { $_.ProcessId })
}
$items = @($found | ForEach-Object {
  $kind = switch -Regex ($_.Name) { '^cmd\\.exe$' { 'cmd'; break }; '^node\\.exe$' { 'node'; break }; '^codex.*\\.exe$' { 'codex'; break }; default { 'other' } }
  @{ pid = $_.ProcessId; parent = $_.ParentProcessId; kind = $kind; kernel_time = $_.KernelModeTime; user_time = $_.UserModeTime }
})
ConvertTo-Json -Compress -Depth 4 -InputObject @{ processes = $items; truncated = ($ids.Count -gt 0) }
"""
    try:
        powershell = (
            Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        )
        return collect_version_snapshot(
            [
                str(powershell),
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script.replace("$ROOT_PID", str(pid)),
            ]
        )
    except Exception as exc:
        return {"status": "unavailable", "error_type": type(exc).__name__}


def run_logged_command(command, *, cwd, env, timeout, build_log, redact, probe=None) -> str:
    timed_out = False
    evidence = None
    phase = "start"
    try:
        with managed_process(
            [str(x) for x in command],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
        ) as proc:
            phase = "communicate"
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                if probe is not None:
                    evidence = {
                        "phase": "command-timeout",
                        "command_timed_out": True,
                        "timestamp": dt.datetime.now(dt.UTC).isoformat(),
                        "timeout_seconds": timeout,
                        "pid": proc.pid,
                        "returncode_before_cleanup": proc.poll(),
                        "process_tree": version_timeout_snapshot(proc.pid),
                    }
                    probe.update(evidence)
            phase = "cleanup"
    except Exception as exc:
        if probe is not None and phase == "cleanup":
            if evidence is None:
                probe.update(
                    {
                        "timestamp": dt.datetime.now(dt.UTC).isoformat(),
                        "pid": proc.pid,
                        "process_tree": version_timeout_snapshot(proc.pid),
                    }
                )
            probe.update(
                {
                    "returncode_after_cleanup": proc.poll(),
                    "cleanup_error_type": type(exc).__name__,
                    "phase": "cleanup-error",
                }
            )
        raise
    if evidence is not None and probe is not None:
        probe["returncode_after_cleanup"] = proc.returncode
    if timed_out:
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            if probe is not None:
                probe["phase"] = "pipe-drain-timeout"
            raise
    with build_log.open("a") as log:
        log.write(redact(stdout + stderr))
    if timed_out:
        raise RuntimeError(f"{command[0]} exceeded {timeout}s; see {build_log}")
    if proc.returncode:
        raise RuntimeError(f"{command[0]} failed; see {build_log}\n" + redact(stderr[-2000:]))
    return stdout.strip()


def sha512_digest(value: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{128}", value):
        raise argparse.ArgumentTypeError("Use a 128-character hex SHA-512 digest.")
    return value.lower()


def exact_antigravity_build(value: str) -> str:
    if not re.fullmatch(r"\d+\.\d+\.\d+-\d+", value):
        raise argparse.ArgumentTypeError(
            "Use an exact Antigravity build, <version>-<build id>, for example "
            "1.5.4-5037094733742080 (from the release manifest's url)."
        )
    return value


def antigravity_archive_path(system: str, machine: str) -> str:
    path = ANTIGRAVITY_ARCHIVES.get((system, machine.lower()))
    if path is None:
        raise RuntimeError(f"No Antigravity CLI build for {system}/{machine}.")
    return path


def antigravity_archive_url(build: str, system: str, machine: str) -> str:
    return ANTIGRAVITY_RELEASE_URL.format(
        build=build, path=antigravity_archive_path(system, machine)
    )


def antigravity_expected_sha512(
    build: str, system: str, machine: str, override: str | None = None
) -> str:
    """The digest the downloaded archive must have: ``override``, else the pinned table entry."""
    if override:
        return override.lower()
    expected = ANTIGRAVITY_SHA512.get((build, antigravity_archive_path(system, machine)))
    if expected is None:
        raise RuntimeError(
            f"No pinned SHA-512 for Antigravity CLI {build} on {system}/{machine}. Add it to "
            "ANTIGRAVITY_SHA512 from the release manifest, or pass --antigravity-sha512."
        )
    return expected


def exact_vscode_version(value: str) -> str:
    if not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise argparse.ArgumentTypeError("Use an exact VS Code version, for example 1.144.0.")
    return value


def sha256_digest(value: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise argparse.ArgumentTypeError("Use a 64-character hex SHA-256 digest.")
    return value.lower()


def vscode_archive_platform(system: str, machine: str) -> str:
    name = VSCODE_ARCHIVES.get((system, machine.lower()))
    if name is None:
        raise RuntimeError(f"No pinned VS Code archive for {system}/{machine}.")
    return name


def vscode_archive_url(version: str, system: str, machine: str) -> str:
    return VSCODE_RELEASE_URL.format(
        version=version, platform=vscode_archive_platform(system, machine)
    )


def vscode_expected_sha256(
    version: str, system: str, machine: str, override: str | None = None
) -> str:
    """The digest the downloaded archive must have: ``override``, else the pinned table entry."""
    if override:
        return override.lower()
    expected = VSCODE_SHA256.get((version, vscode_archive_platform(system, machine)))
    if expected is None:
        raise RuntimeError(
            f"No pinned SHA-256 for VS Code {version} on {system}/{machine}. Add it to "
            "VSCODE_SHA256 from the update service, or pass --vscode-sha256."
        )
    return expected


def download_archive(url: str, archive: Path, algorithm: str) -> str:
    for attempt in range(3):
        digest = hashlib.new(algorithm)
        try:
            with urllib.request.urlopen(url, timeout=300) as response, archive.open("wb") as file:  # noqa: S310
                while chunk := response.read(1 << 20):
                    digest.update(chunk)
                    file.write(chunk)
                length = getattr(response, "headers", {}).get("Content-Length")
                if length is not None and file.tell() < int(length):
                    # Streaming reads can return EOF silently for a truncated response.
                    raise http.client.IncompleteRead(b"", int(length) - file.tell())
            return digest.hexdigest()
        except (OSError, http.client.IncompleteRead) as exc:
            archive.unlink(missing_ok=True)
            if isinstance(exc, urllib.error.HTTPError):
                retry = exc.code in (408, 429, 500, 502, 503, 504)
                exc.close()
            else:
                retry = _is_transient_transport(exc)
            if not retry or attempt == 2:
                raise
            print(f"Archive download interrupted ({type(exc).__name__}); retrying.", flush=True)
            time.sleep(2 * (attempt + 1))


def install_vscode(version: str, destination: Path, *, sha256: str | None = None) -> dict:
    """Download a pinned VS Code archive and extract it whole into ``destination``.

    The archive's SHA-256 is checked before anything is extracted. Returns the `code` command and
    the version of the Copilot Chat extension the archive bundles."""
    import tarfile
    import zipfile

    system, machine = sys.platform, platform.machine()
    url = vscode_archive_url(version, system, machine)
    expected = vscode_expected_sha256(version, system, machine, sha256)
    destination.mkdir(parents=True, exist_ok=True)
    windows = vscode_archive_platform(system, machine).startswith("win32")
    archive = destination / ("vscode.zip" if windows else "vscode.tar.gz")
    digest = download_archive(url, archive, "sha256")
    if digest != expected:
        archive.unlink()
        raise RuntimeError(f"{url} has SHA-256 {digest}, expected {expected}.")
    if windows:
        # The Windows archive has no top-level folder.
        root = destination / "VSCode-win32-x64"
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(root)
        command = root / "bin" / f"{NATIVE_AGENT_BINARIES['vscode']}.cmd"
    else:
        root = destination / "VSCode-linux-x64"
        with tarfile.open(archive) as bundle:
            bundle.extractall(destination, filter="data")
        command = root / "bin" / NATIVE_AGENT_BINARIES["vscode"]
    archive.unlink()
    if not command.is_file():
        raise RuntimeError(f"{url} has no {command.relative_to(root)}.")
    # Windows keeps the app under a folder named for the build's commit.
    copilot_chat = next(
        iter(
            (
                *root.glob("resources/app/extensions/copilot/package.json"),
                *root.glob("*/resources/app/extensions/copilot/package.json"),
            )
        ),
        None,
    )
    if copilot_chat is None:
        raise RuntimeError(f"{url} bundles no Copilot Chat extension.")
    return {
        "url": url,
        "sha256": digest,
        "path": str(command),
        "copilot_chat": json.loads(copilot_chat.read_text(encoding="utf-8"))["version"],
    }


def install_native_agent(
    agent: str, build: str, destination: Path, *, sha512: str | None = None
) -> dict:
    """Download a pinned native agent build into ``destination``; never runs an installer.

    The archive's SHA-512 is checked against the pinned value before anything is extracted."""
    import tarfile

    assert agent == "antigravity", agent
    system, machine = sys.platform, platform.machine()
    url = antigravity_archive_url(build, system, machine)
    expected = antigravity_expected_sha512(build, system, machine, sha512)
    archive = destination / "agy.tar.gz"
    destination.mkdir(parents=True, exist_ok=True)
    digest = download_archive(url, archive, "sha512")
    if digest != expected:
        archive.unlink()
        raise RuntimeError(f"{url} has SHA-512 {digest}, expected {expected}.")
    with tarfile.open(archive) as bundle:
        try:
            member = bundle.getmember("antigravity")
        except KeyError as err:
            raise RuntimeError(f"{url} has no antigravity binary.") from err
        if not member.isfile():
            raise RuntimeError(f"{url} has no antigravity binary.")
        source = bundle.extractfile(member)
        assert source is not None
        binary = destination / NATIVE_AGENT_BINARIES[agent]
        binary.write_bytes(source.read())
    binary.chmod(0o755)
    archive.unlink()
    return {"url": url, "sha512": digest, "path": str(binary)}


def exact_npm_version(value: str) -> str:
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", value):
        raise argparse.ArgumentTypeError(
            "Use an exact version, for example 2.1.323; not latest/^/~."
        )
    return value


def select_marker(marker: str) -> str:
    """Compose the -m marker a run passes to pytest.

    Advisory-marked cases are excluded unless the expression selects them by
    name, so required CI's lanes never run the quarantined cases while a lane
    that names the marker (the scheduled advisory workflow, harness-latest)
    selects them.
    """
    if re.search(r"\badvisory\b", marker):
        return marker
    # Group a top-level `or` so the exclusion covers the whole expression.
    depth = 0
    for index, char in enumerate(marker):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0 and marker[index : index + 4] == " or ":
            return f"({marker}) and not advisory"
    return f"{marker} and not advisory"


QUARANTINE_SKIP_PREFIX = "quarantined (flaky):"


def quarantine_list_path() -> str | None:
    """The CI quarantine list for the plugin in the isolated pytest, if this run has one."""
    explicit = os.environ.get("UG_QUARANTINE_FILE")
    if explicit:
        return explicit
    temp = os.environ.get("RUNNER_TEMP")
    default = Path(temp) / "quarantine" / "quarantine.json" if temp else None
    return str(default) if default and default.is_file() else None


def quarantined_skips(junit: Path) -> int:
    """Count JUnit skips whose message carries the quarantine prefix (anything else is a real skip)."""
    return sum(
        1
        for case in ET.parse(junit).getroot().iter("testcase")
        for skipped in case.findall("skipped")
        if (skipped.get("message") or "").startswith(QUARANTINE_SKIP_PREFIX)
    )


def require_only_quarantine_skips(
    junit: Path, skipped_total: int, *, recovery: bool = False
) -> int:
    """Return the quarantine skip count; recovery requires every selected test to run."""
    quarantined = quarantined_skips(junit)
    if skipped_total != quarantined or (recovery and skipped_total):
        raise RuntimeError("Requested integration tests were skipped; see junit.xml.")
    return quarantined


def check_test_execution(totals: dict, quarantined: int, exitcode: int) -> bool:
    """Distinguish an empty selection from a lane entirely covered by quarantine.

    Returns whether every selected test was quarantined: such a lane passes having run nothing,
    so it is surfaced as a CI warning and in the report rather than only in the log."""
    if exitcode:
        return False
    if not totals["tests"]:
        raise RuntimeError("No integration tests executed; see the selected pytest filters.")
    if totals["tests"] != quarantined:
        return False
    print(f"::warning::All {quarantined} selected integration tests are quarantined; none ran.")
    return True


def arguments(
    argv: list[str] | None = None,
    *,
    platform_name: str | None = None,
    environment: Mapping[str, str] | None = None,
):
    platform_name = os.name if platform_name is None else platform_name
    environment = os.environ if environment is None else environment
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--ug-version", default="checkout", help="Exact ug release, or checkout.")
    source.add_argument(
        "--ug-wheel", type=Path, help="Previously built wheel to reproduce a release."
    )
    parser.add_argument("--entry-point", choices=["ug", "ucode"], default="ug")
    parser.add_argument("--claude-version", type=exact_npm_version)
    parser.add_argument("--codex-version", type=exact_npm_version)
    parser.add_argument("--opencode-version", type=exact_npm_version)
    parser.add_argument("--copilot-version", type=exact_npm_version)
    parser.add_argument(
        "--antigravity-build",
        type=exact_antigravity_build,
        help="Exact Antigravity CLI build to download (Linux and macOS), e.g. 1.5.4-5037094733742080.",
    )
    parser.add_argument(
        "--antigravity-sha512",
        type=sha512_digest,
        help="Expected SHA-512 of the --antigravity-build archive, for a build not pinned in "
        "ANTIGRAVITY_SHA512 (copy it from the release manifest).",
    )
    parser.add_argument(
        "--vscode-version",
        type=exact_vscode_version,
        help="Exact VS Code version to download (Linux and Windows x64), e.g. 1.144.0. Needs "
        "--copilot-version: "
        "ug sets up VS Code as part of the Copilot setup.",
    )
    parser.add_argument(
        "--vscode-sha256",
        type=sha256_digest,
        help="Expected SHA-256 of the --vscode-version archive, for a version not pinned in "
        "VSCODE_SHA256 (copy `sha256hash` from the update service).",
    )
    parser.add_argument("--claude-model", default=environment.get("UG_INTEGRATION_CLAUDE_MODEL"))
    parser.add_argument("--codex-model", default=environment.get("UG_INTEGRATION_CODEX_MODEL"))
    parser.add_argument(
        "--opencode-model", default=environment.get("UG_INTEGRATION_OPENCODE_MODEL")
    )
    parser.add_argument("--copilot-model", default=environment.get("UG_INTEGRATION_COPILOT_MODEL"))
    parser.add_argument(
        "--antigravity-model", default=environment.get("UG_INTEGRATION_ANTIGRAVITY_MODEL")
    )
    parser.add_argument(
        "--claude-provider",
        default="main.ucode.dont_delete_ci_company_anthropic_mps",
        help="Existing Anthropic MPS selected in the configure CUJ.",
    )
    parser.add_argument(
        "--claude-relayed-provider",
        default="main.ucode.ci_e2e_anthropic_relay_mps",
        help="Existing relayed (subscription-relay) Anthropic MPS for the hybrid-routing CUJ.",
    )
    parser.add_argument(
        "--copilot-seat-provider",
        default="main.ucode.ci_e2e_copilot_seat_relay_mps",
        help="Existing Model Provider Service that relays GitHub Copilot seats, for the seat CUJs.",
    )
    parser.add_argument(
        "--claude-foundry-provider",
        default="main.ucode.ci_foundry_claude_mps",
        help="Existing Microsoft Foundry MPS serving Claude over Anthropic Messages.",
    )
    parser.add_argument(
        "--claude-foundry-provider-model",
        default="claude-haiku-5-5",
        help="Haiku deployment used by the Microsoft Foundry headless journey.",
    )
    parser.add_argument(
        "--claude-foundry-provider-default-model",
        default="claude-sonnet-5-5",
        help="Sonnet deployment selected by a plain launch through the Microsoft Foundry MPS.",
    )
    parser.add_argument(
        "--claude-custom-provider",
        default="main.ucode.ci_custom_foundry_claude_mps",
        help="Existing custom MPS serving Foundry Messages for the Claude file task.",
    )
    parser.add_argument(
        "--claude-custom-provider-model",
        default="claude-sonnet-5-5",
        help="Sonnet deployment selected by a plain launch through the custom Foundry MPS.",
    )
    parser.add_argument(
        "--claude-provider-model",
        default="claude-haiku-4-5-20251001",
        help="Only model exposed by the Anthropic MPS discovery fixture.",
    )
    parser.add_argument(
        "--claude-bedrock-allow-all-provider",
        default="main.ucode.ci_bedrock_runtime_svc_cred_all_models",
        help="Bedrock runtime MPS (UC service credential) with allow_all_targets and no declared targets, for the #811 CUJ.",
    )
    parser.add_argument(
        "--claude-bedrock-allow-all-model",
        default="us.anthropic.claude-sonnet-5-5",
        help="Explicit Bedrock model id the allow_all CUJ pins (the service declares no targets).",
    )
    parser.add_argument(
        "--claude-bedrock-provider",
        default="main.ucode.ci_bedrock_runtime_svc_cred_filtered_models",
        help="AWS Bedrock runtime MPS (UC service credential) with a restricted allowed-models set (Sonnet 5.5 + Opus 5.5), selected in the configure CUJ.",
    )
    parser.add_argument(
        "--claude-bedrock-mantle-provider",
        default="main.ucode.ci_bedrock_mantle_svc_cred_claude",
        help="Bedrock Mantle MPS (UC service credential, us-east-1) with allow_all_targets, serving Claude.",
    )
    parser.add_argument(
        "--claude-bedrock-mantle-model",
        default="anthropic.claude-opus-5-5",
        help="Mantle model id the Claude Mantle CUJ pins.",
    )
    parser.add_argument(
        "--codex-bedrock-runtime-provider",
        default="main.ucode.ci_bedrock_runtime_svc_cred_all_models",
        help="Bedrock runtime MPS (UC service credential) with allow_all_targets, serving GPT-5.6 over Responses.",
    )
    parser.add_argument(
        "--codex-bedrock-runtime-model",
        default="us.openai.gpt-5.6-terra",
        help="Bedrock inference-profile id the Codex runtime CUJ pins.",
    )
    parser.add_argument(
        "--codex-bedrock-mantle-provider",
        default="main.ucode.ci_bedrock_mantle_svc_cred_gpt",
        help="Bedrock Mantle MPS (UC service credential, us-west-2) with allow_all_targets, serving GPT-5.6 over Responses.",
    )
    parser.add_argument(
        "--codex-bedrock-mantle-model",
        default="openai.gpt-5.6-terra",
        help="Mantle model id the Codex Mantle CUJ pins.",
    )
    parser.add_argument(
        "--antigravity-provider",
        default="main.ucode.ci-gemini-mps",
        help="Existing Gemini Enterprise MPS selected in the Antigravity External Models CUJs.",
    )
    parser.add_argument(
        "--antigravity-provider-models",
        # gemini-4-argon is left out: it keeps timing out before response headers in CI.
        default="gemini-3.8-flash",
        help="Comma-separated targets of --antigravity-provider, newest first, each run as a "
        "task with --model; the first is the one `ug configure` pins.",
    )
    parser.add_argument(
        "--codex-provider",
        default="main.ucode.ci_openai_mps",
        help="Existing OpenAI MPS selected in the configure CUJ.",
    )
    parser.add_argument(
        "--codex-relayed-provider",
        default="main.ucode.ci_e2e_openai_relay_mps",
        help="Existing relayed OpenAI MPS for the Codex login and inference check.",
    )
    parser.add_argument(
        "--codex-custom-provider",
        default="main.ucode.ci_custom_azure_openai_mps",
        help="Existing custom MPS serving Azure OpenAI Responses for the Codex file task.",
    )
    parser.add_argument(
        "--codex-custom-provider-model",
        default="gpt-6-luna",
        help="Deployment used by the Codex custom-provider file task.",
    )
    parser.add_argument(
        "--codex-provider-model",
        default="gpt-6-luna",
        help="Model allowed by the OpenAI MPS selected in the configure CUJ.",
    )
    parser.add_argument(
        "--codex-azure-provider",
        default="main.ucode.ci_azure_openai_mps",
        help="Existing Azure OpenAI MPS (reasoning-capable model) for the Codex azure_openai CUJ.",
    )
    parser.add_argument(
        "--codex-azure-provider-model",
        default="gpt-6-luna",
        help="Reasoning-capable model allowed by the Azure OpenAI MPS.",
    )
    parser.add_argument(
        "--codex-foundry-provider",
        default="main.ucode.ci_foundry_mps",
        help="Existing Microsoft Foundry MPS (reasoning-capable model) for the Codex foundry CUJ.",
    )
    parser.add_argument(
        "--codex-foundry-provider-model",
        default="gpt-6-luna",
        help="Reasoning-capable model allowed by the Microsoft Foundry MPS.",
    )
    parser.add_argument(
        "--parent-schema",
        default="main.ucode",
        help="Schema containing the dedicated model-discovery Model Services.",
    )
    parser.add_argument(
        "--claude-parent-model",
        default="main.ucode.ci_e2e_claude",
        help="Claude-compatible Model Service in --parent-schema.",
    )
    parser.add_argument(
        "--codex-parent-model",
        default="main.ucode.ci_e2e_codex",
        help="Codex-compatible Model Service in --parent-schema.",
    )
    parser.add_argument("--python", default=sys.executable, help="Python 3.12+ path or uv version.")
    parser.add_argument("--dependency", action="append", default=[], metavar="PACKAGE==VERSION")
    parser.add_argument("--constraints", type=Path, help="Replay a previous dependencies.txt.")
    parser.add_argument(
        "--npm-lock", type=Path, help="Replay a previous npm-lock.json with npm ci."
    )
    parser.add_argument(
        "--default-index", default=environment.get("UV_DEFAULT_INDEX", "https://pypi.org/simple")
    )
    parser.add_argument("--npm-registry", default="https://registry.npmjs.org")
    parser.add_argument("--package-auth", choices=("none", "jfrog-oidc"), default="none")
    parser.add_argument(
        "--smart-router-name",
        default=environment.get("SMART_ROUTER_NAME"),
        help="Explicit router recipe for smart-routing journeys.",
    )
    parser.add_argument("--profile", help="Explicit Databricks profile to mint the live bearer.")
    parser.add_argument("--workspace", default=environment.get("UCODE_TEST_WORKSPACE"))
    parser.add_argument(
        "--second-workspace",
        default=environment.get("UCODE_TEST_SECOND_WORKSPACE"),
        help="Second real workspace for workspace_switch CUJs; requires DATABRICKS_SECOND_BEARER.",
    )
    parser.add_argument("--warehouse-id", default=os.environ.get("UG_INTEGRATION_WAREHOUSE_ID"))
    parser.add_argument("--output", type=Path, help="New results directory; never reused.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--installation-only", action="store_true", help="No workspace calls.")
    mode.add_argument(
        "--headless-only",
        action="store_true",
        help="Run one real noninteractive prompt journey for each selected agent.",
    )
    mode.add_argument(
        "--desktop-app",
        # /integration-test runs the default branch's workflow, which may still pass the old name.
        "--macos-desktop",
        action="store_true",
        help="Also collect the journeys that drive a desktop app (ChatGPT, GitHub Copilot).",
    )
    parser.add_argument(
        "--test-shard",
        help="Run only this shard's cases of the selected lane, e.g. 1/4 (tests/integration/conftest.py).",
    )
    parser.add_argument(
        "--shard-lane",
        help="Lane key into tests/live_test_times.json that balances --test-shard, e.g. full-claude.",
    )
    parser.add_argument(
        "--tests-file",
        type=Path,
        help="Run exactly the repo-relative node ids listed in this file (one per line) "
        "instead of the lane's marker selection. The Scheduled Flaky Test Runs workflow "
        "uses this to run only quarantined cases in the lane that owns them.",
    )
    parser.add_argument(
        "pytest_args", nargs=argparse.REMAINDER, help="After --, pass pytest filters."
    )
    args = parser.parse_args(argv)
    # Only selection/early-stop controls are accepted. Pytest configuration,
    # plugins and report destinations are part of the suite's isolation contract.
    filters = argparse.ArgumentParser(add_help=False)
    filters.add_argument("-k")
    filters.add_argument("-m")
    filters.add_argument("-x", action="store_true")
    filters.add_argument("--maxfail", type=int)
    extra = args.pytest_args[1:] if args.pytest_args[:1] == ["--"] else args.pytest_args
    selected = filters.parse_args(extra)
    marker = selected.m or "live"
    if args.installation_only:
        marker = f"installation and ({selected.m})" if selected.m else "installation"
    marker = select_marker(marker)
    args.pytest_args = []
    for flag, value in (("-k", selected.k), ("-m", marker), ("--maxfail", selected.maxfail)):
        if value is not None and not args.tests_file:
            args.pytest_args.extend([flag, str(value)])
    if selected.x and not args.tests_file:
        args.pytest_args.append("-x")
    if args.tests_file and (selected.m or selected.k or selected.x or selected.maxfail):
        parser.error("Pass --tests-file alone, without -k/-m/-x/--maxfail filters.")
    if args.tests_file and args.test_shard:
        parser.error("Pass --tests-file alone, without --test-shard.")
    if args.tests_file:
        # A quarantined case that passes only on rerun has not recovered; override the
        # suite ini's `--reruns 1` so the recovery run reports its first outcome.
        args.pytest_args.extend(["--reruns", "0"])
    if args.vscode_version and not args.copilot_version:
        # Without a pinned Copilot CLI, `ug configure --agents copilot` installs the latest one.
        parser.error("--vscode-version requires --copilot-version.")
    if args.vscode_version and args.headless_only:
        parser.error("VS Code has no headless journey; drop --headless-only.")
    if (args.test_shard is None) != (args.shard_lane is None):
        parser.error("Pass --test-shard and --shard-lane together.")
    if not (
        args.claude_version
        or args.codex_version
        or args.opencode_version
        or args.copilot_version
        or args.antigravity_build
    ):
        parser.error(
            "Select --claude-version, --codex-version, --opencode-version, --copilot-version "
            "and/or --antigravity-build explicitly."
        )
    # The release archive names the version before its build id.
    args.antigravity_version = (
        args.antigravity_build.rsplit("-", 1)[0] if args.antigravity_build else None
    )
    if args.ug_version != "checkout" and not re.fullmatch(
        r"[0-9][0-9A-Za-z.!+_-]*", args.ug_version
    ):
        parser.error(
            "--ug-version must be an exact release, or checkout; use --ug-wheel for a file."
        )
    for dependency in args.dependency:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.!+-]+", dependency):
            parser.error("--dependency requires an exact PACKAGE==VERSION constraint.")
    if not args.installation_only:
        if not args.workspace or not args.workspace.startswith("https://"):
            parser.error(
                "Set UCODE_TEST_WORKSPACE to the existing e2e workspace, or use --workspace."
            )
        has_client_creds = bool(
            environment.get("DATABRICKS_CLIENT_ID", "").strip()
            and environment.get("DATABRICKS_CLIENT_SECRET", "").strip()
        )
        if not (
            args.profile or environment.get("DATABRICKS_BEARER", "").strip() or has_client_creds
        ):
            parser.error(
                "Provide the e2e DATABRICKS_BEARER, service-principal "
                "DATABRICKS_CLIENT_ID/DATABRICKS_CLIENT_SECRET, or select --profile explicitly."
            )
    return args


def isolated_base_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Carry platform settings and explicitly selected test inputs into the runner."""
    keep = (
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "LANG",
        "LC_ALL",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "GITHUB_RUN_ID",
        "GITHUB_RUN_ATTEMPT",
        "GITHUB_REPOSITORY",
        "GITHUB_JOB",
        "GITHUB_SHA",
        "UG_UIA_BASELINE_SAMPLE",
        "UG_UIA_PROBE_ASSEMBLY",
        "UG_MODEL_LEDGER",
        "UG_INTEGRATION_OLD_CODEX_BIN_DIR",
        "UG_INTEGRATION_NPM_CACHE",
        "UG_INTEGRATION_COPILOT_APP_CACHE",
        "UG_INTEGRATION_COPILOT_APP_VERSION",
        "UG_INTEGRATION_COPILOT_APP_SHA256",
        "UG_INTEGRATION_COPILOT_APP_REPLACE",
    )
    return {key: environment[key] for key in keep if key in environment}


@contextlib.contextmanager
def package_install_auth(index, registry, mode, environment, *, username="", token=""):
    if mode == "none":
        yield index, dict(environment)
        return
    if mode != "jfrog-oidc":
        raise ValueError("Unknown package authentication mode.")
    if (
        index.rstrip("/") != "https://databricks.jfrog.io/artifactory/api/pypi/db-pypi/simple"
        or registry.rstrip("/") != "https://databricks.jfrog.io/artifactory/api/npm/db-npm"
    ):
        raise ValueError(
            "JFrog package authentication requires the approved db-pypi/db-npm indexes."
        )
    if not username or not token or any(char in username + token for char in "\r\n"):
        raise ValueError("JFrog package authentication requires valid short-lived credentials.")
    with tempfile.TemporaryDirectory(prefix="ug-integration-package-auth-") as directory:
        npmrc = Path(directory) / ".npmrc"
        with os.fdopen(os.open(npmrc, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            stream.write(
                f"registry={registry}\n"
                f"//databricks.jfrog.io/artifactory/api/npm/db-npm/:_authToken={token}\n"
            )
        named_index = f"databricks-pypi={index}"
        yield (
            named_index,
            {
                **environment,
                "UV_DEFAULT_INDEX": named_index,
                "UV_INDEX_DATABRICKS_PYPI_USERNAME": username,
                "UV_INDEX_DATABRICKS_PYPI_PASSWORD": token,
                "NPM_CONFIG_USERCONFIG": str(npmrc),
            },
        )


def main() -> int:
    args = arguments()
    if os.name not in {"nt", "posix"}:
        raise SystemExit("This runner supports Windows, Linux, and macOS.")

    def terminate(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    agents = [agent for agent in ALL_AGENTS if getattr(args, f"{agent}_version")]
    npm_agents = [agent for agent in agents if agent in AGENT_PACKAGES]
    binaries = {name: shutil.which(name) for name in ("uv", "npm", "node", "databricks")}
    required = ["uv", "npm", "node"] + ([] if args.installation_only else ["databricks"])
    missing = [name for name in required if not binaries[name]]
    if missing:
        raise SystemExit("Install these prerequisites first: " + ", ".join(missing))
    if not args.installation_only:
        try:
            present = present_policy_paths(managed_policy_paths(agents))
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
        if present:
            guidance = (
                "Use a clean Windows runner"
                if os.name == "nt"
                else "Use the integration container instead of this host"
            )
            raise SystemExit(
                "Machine-wide agent settings can override the selected test workspace. "
                f"{guidance}: " + ", ".join(present)
            )

    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    output = (args.output or ROOT / ".integration-runs" / stamp).resolve()
    output.mkdir(parents=True, exist_ok=False)
    build_log = output / "install.log"
    # Do not inherit project environments, resolver constraints, pytest options,
    # Python optimization, agent credentials, or npm settings from the caller.
    base_env = isolated_base_environment(os.environ)
    build_home = output / "build-home"
    build_home.mkdir()
    if os.name == "nt":
        temporary = output / "temp"
        local_app_data = build_home / "AppData/Local"
        roaming_app_data = build_home / "AppData/Roaming"
        for path in (temporary, local_app_data, roaming_app_data):
            path.mkdir(parents=True)
        base_env.update(
            {
                "APPDATA": str(roaming_app_data),
                "LOCALAPPDATA": str(local_app_data),
                "TEMP": str(temporary),
                "TMP": str(temporary),
                "TMPDIR": str(temporary),
                "PATHEXT": base_env.get("PATHEXT", WINDOWS_PATHEXT),
            }
        )
    base_env["HOME"] = str(build_home)
    base_env["USERPROFILE"] = str(build_home)
    base_env["npm_config_cache"] = str(output / "npm-cache")
    base_env["npm_config_fetch_retries"] = "2"
    base_env["npm_config_fetch_timeout"] = "30000"
    base_env["UV_HTTP_RETRIES"] = "2"
    base_env["UV_CACHE_DIR"] = str(output / "cache")
    base_env["UV_DEFAULT_INDEX"] = args.default_index
    install_env = base_env
    package_auth = contextlib.ExitStack()
    package_username = os.environ.get("UG_INTEGRATION_PACKAGE_USERNAME", "")
    package_token = os.environ.get("UG_INTEGRATION_PACKAGE_TOKEN", "")
    bearer = os.environ.get("DATABRICKS_BEARER", "").strip()
    second_bearer = os.environ.get("DATABRICKS_SECOND_BEARER", "").strip()
    oauth_token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
    codex_access_token = os.environ.get("CODEX_ACCESS_TOKEN", "").strip()
    copilot_seat_github_token = os.environ.get("COPILOT_SEAT_GITHUB_TOKEN", "").strip()
    copilot_app_login = os.environ.get("COPILOT_APP_LOGIN", "").strip()
    client_secrets = (os.environ.get("DATABRICKS_CLIENT_SECRET", ""),)

    def redact(value: str) -> str:
        return redact_secrets(
            value,
            (
                bearer,
                second_bearer,
                oauth_token,
                codex_access_token,
                copilot_seat_github_token,
                copilot_app_login,
                *copilot_app_login_values(copilot_app_login),
                *client_secrets,
                package_username,
                package_token,
                urllib.parse.quote(package_token, safe=""),
                base64.b64encode(f"{package_username}:{package_token}".encode()).decode()
                if package_token
                else "",
            ),
        )

    def run(command, *, cwd=output, env=None, timeout=600, probe=None) -> str:
        if env is None:
            env = install_env
        if probe is not None:
            for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB", "GITHUB_SHA"):
                value = os.environ.get(key, "")
                probe[key.lower()] = value if re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value) else None
        try:
            return run_logged_command(
                command,
                cwd=cwd,
                env=env,
                timeout=timeout,
                build_log=build_log,
                redact=redact,
                probe=probe,
            )
        finally:
            if probe and "phase" in probe:
                report["version_probe_timeout"] = probe

    report = {
        "shard": args.test_shard or "",
        "shard_lane": args.shard_lane or "",
        "requested": {
            "ug": str(args.ug_wheel) if args.ug_wheel else args.ug_version,
            "entry_point": args.entry_point,
            "package_auth": args.package_auth,
            "claude": args.claude_version,
            "codex": args.codex_version,
            "opencode": args.opencode_version,
            "copilot": args.copilot_version,
            "antigravity": args.antigravity_build,
            "vscode": args.vscode_version,
            "claude_model": args.claude_model,
            "codex_model": args.codex_model,
            "smart_router_name": args.smart_router_name,
            "opencode_model": args.opencode_model,
            "copilot_model": args.copilot_model,
            "antigravity_model": args.antigravity_model,
            "claude_provider": args.claude_provider,
            "claude_custom_provider": args.claude_custom_provider,
            "claude_relayed_provider": args.claude_relayed_provider,
            "claude_foundry_provider": args.claude_foundry_provider,
            "claude_foundry_provider_model": args.claude_foundry_provider_model,
            "claude_foundry_provider_default_model": args.claude_foundry_provider_default_model,
            "claude_provider_model": args.claude_provider_model,
            "claude_custom_provider_model": args.claude_custom_provider_model,
            "claude_bedrock_allow_all_provider": args.claude_bedrock_allow_all_provider,
            "claude_bedrock_allow_all_model": args.claude_bedrock_allow_all_model,
            "claude_bedrock_provider": args.claude_bedrock_provider,
            "claude_bedrock_mantle_provider": args.claude_bedrock_mantle_provider,
            "claude_bedrock_mantle_model": args.claude_bedrock_mantle_model,
            "codex_bedrock_runtime_provider": args.codex_bedrock_runtime_provider,
            "codex_bedrock_runtime_model": args.codex_bedrock_runtime_model,
            "codex_bedrock_mantle_provider": args.codex_bedrock_mantle_provider,
            "codex_bedrock_mantle_model": args.codex_bedrock_mantle_model,
            "antigravity_provider": args.antigravity_provider,
            "antigravity_provider_models": args.antigravity_provider_models,
            "codex_provider": args.codex_provider,
            "codex_relayed_provider": args.codex_relayed_provider,
            "codex_custom_provider": args.codex_custom_provider,
            "codex_provider_model": args.codex_provider_model,
            "codex_custom_provider_model": args.codex_custom_provider_model,
            "codex_azure_provider": args.codex_azure_provider,
            "codex_azure_provider_model": args.codex_azure_provider_model,
            "codex_foundry_provider": args.codex_foundry_provider,
            "codex_foundry_provider_model": args.codex_foundry_provider_model,
            "parent_schema": args.parent_schema,
            "claude_parent_model": args.claude_parent_model,
            "codex_parent_model": args.codex_parent_model,
            "dependencies": args.dependency,
            "workspace": args.workspace,
            "second_workspace": args.second_workspace,
            "warehouse_id": args.warehouse_id,
        },
        "platform": platform.platform(),
        "installation_only": args.installation_only,
        "headless_only": args.headless_only,
        "post_test_seconds": 0.0,
    }
    manifest = output / "versions.json"
    exitcode = 1
    post_test_started = None
    recovery = bool(args.tests_file or os.environ.get("UG_QUARANTINE_ONLY"))
    try:
        install_index, install_env = package_auth.enter_context(
            package_install_auth(
                args.default_index,
                args.npm_registry,
                args.package_auth,
                base_env,
                username=package_username,
                token=package_token,
            )
        )
        quarantine_file = quarantine_list_path()
        if recovery and (not quarantine_file or not Path(quarantine_file).is_file()):
            raise RuntimeError("Recovery requires the quarantine list file.")
        print(f"Installing selected versions. Results: {output}", flush=True)
        uv = binaries["uv"]
        runtime, testenv = output / "ug-runtime", output / "test-runtime"
        for path in (runtime, testenv):
            run([uv, "venv", "--python", args.python, path])
        python = venv_executable(runtime, "python")
        test_python = venv_executable(testenv, "python")
        report["python"] = run([python, "--version"])
        report["uv"] = run([uv, "--version"])
        report["node"] = run([binaries["node"], "--version"])
        report["npm"] = run([binaries["npm"], "--version"])
        if binaries["databricks"]:
            report["databricks"] = run([binaries["databricks"], "--version"])

        if args.ug_wheel:
            wheel = args.ug_wheel.resolve()
            if not wheel.is_file() or wheel.suffix != ".whl":
                raise RuntimeError(f"Wheel does not exist: {wheel}")
        elif args.ug_version == "checkout":
            if not (ROOT / "pyproject.toml").is_file():
                raise RuntimeError(
                    "No checkout in this image. Pass --ug-version or mount --ug-wheel."
                )
            wheels = output / "wheels"
            try:
                run(
                    [uv, "build", "--wheel", "--out-dir", wheels, ROOT],
                    cwd=ROOT,
                )
            except (RuntimeError, OSError, subprocess.TimeoutExpired):
                capture_index_connection(
                    args.default_index, output, env=base_env, shard=args.test_shard or "unsharded"
                )
                raise
            (wheel,) = wheels.glob("*.whl")
            report["git_commit"] = run(["git", "rev-parse", "HEAD"], cwd=ROOT)
            report["tracked_diff"] = run(
                ["git", "diff", "HEAD", "--", "src", "pyproject.toml"], cwd=ROOT
            )
        else:
            wheel = None

        if wheel:
            report["wheel_sha256"] = hashlib.sha256(wheel.read_bytes()).hexdigest()
        # File URIs preserve spaces in paths parsed by uv's requirement options.
        package = wheel.as_uri() if wheel else f"unity-gateway=={args.ug_version}"
        constraints = output / "requested-constraints.txt"
        constraints.write_text(
            (args.constraints.read_text() if args.constraints else "")
            + "\n"
            + "\n".join(args.dependency)
        )
        run(
            [
                uv,
                "pip",
                "install",
                "--python",
                python,
                "--default-index",
                install_index,
                "--constraint",
                constraints.as_uri(),
                package,
            ],
        )
        run([uv, "pip", "check", "--python", python])
        freeze = run([uv, "pip", "freeze", "--python", python])
        (output / "installed.txt").write_text(freeze + "\n")
        (output / "dependencies.txt").write_text(
            "\n".join(
                line
                for line in freeze.splitlines()
                if not re.match(r"(?:unity-gateway|ucode)(?:==|\s*@)", line)
            )
            + "\n"
        )
        # The report proves we imported site-packages, not src/ via an editable install.
        report["package"] = json.loads(
            run(
                [
                    python,
                    "-c",
                    (
                        "import importlib.metadata as m, json, ucode\n"
                        "try:\n"
                        "    dist = m.distribution('unity-gateway')\n"
                        "except m.PackageNotFoundError:\n"
                        "    dist = m.distribution('ucode')\n"
                        "print(json.dumps({'distribution': dist.metadata['Name'], "
                        "'version': dist.version, 'path': ucode.__file__}))"
                    ),
                ]
            )
        )
        package_path = Path(report["package"]["path"]).resolve()
        if not package_path.is_relative_to(runtime):
            raise RuntimeError(
                f"Application was imported outside its isolated environment: {package_path}"
            )
        runtime_bin = python.parent
        binary = venv_executable(runtime, args.entry_point)
        if not binary.is_file():
            raise RuntimeError(
                f"Selected release has no {args.entry_point} entry point; try --entry-point ucode."
            )

        npm_prefix = output / "agents"
        npm_prefix.mkdir()
        if not npm_agents:
            pass
        elif args.npm_lock:
            (npm_prefix / "package.json").write_text(
                json.dumps(
                    {
                        "dependencies": {
                            AGENT_PACKAGES[a]: getattr(args, f"{a}_version") for a in npm_agents
                        }
                    }
                )
            )
            shutil.copyfile(args.npm_lock, npm_prefix / "package-lock.json")
            run(
                [
                    binaries["npm"],
                    "ci",
                    "--prefix",
                    npm_prefix,
                    "--no-audit",
                    "--no-fund",
                    "--registry",
                    args.npm_registry,
                ],
            )
        else:
            run(
                [
                    binaries["npm"],
                    "install",
                    "--prefix",
                    npm_prefix,
                    "--no-audit",
                    "--no-fund",
                    "--save-exact",
                    "--registry",
                    args.npm_registry,
                    *[f"{AGENT_PACKAGES[a]}@{getattr(args, f'{a}_version')}" for a in npm_agents],
                ],
            )
        if npm_agents:
            shutil.copyfile(npm_prefix / "package-lock.json", output / "npm-lock.json")
            report["npm_packages"] = json.loads(
                run(
                    [
                        binaries["npm"],
                        "ls",
                        "--prefix",
                        npm_prefix,
                        "--depth=0",
                        "--json",
                    ]
                )
            )["dependencies"]
        agent_bin = npm_prefix / "node_modules/.bin"
        native_bin = output / "native-agents"
        report["native_agents"] = {}
        if "antigravity" in agents:
            report["native_agents"]["antigravity"] = install_native_agent(
                "antigravity", args.antigravity_build, native_bin, sha512=args.antigravity_sha512
            )
        if "vscode" in agents:
            report["native_agents"]["vscode"] = install_vscode(
                args.vscode_version, native_bin / "vscode", sha256=args.vscode_sha256
            )
        agent_commands = {
            agent: (
                Path(report["native_agents"][agent]["path"])
                if agent in NATIVE_AGENT_BINARIES
                else npm_executable(agent_bin, agent)
            )
            for agent in agents
        }
        # Expose only selected executables to tested programs; other installed
        # developer agents cannot be discovered accidentally via inherited PATH.
        tool_bin = output / "tools"
        tool_bin.mkdir()
        for name in ("node", "databricks"):
            if binaries[name]:
                source = Path(binaries[name]).resolve()
                if os.name == "nt":
                    # Windows runner accounts cannot be assumed to hold the
                    # privilege required for symlinks. Prefer a hard link and
                    # fall back to a copy when tool and output are on different volumes.
                    destination = tool_bin / source.name
                    try:
                        os.link(source, destination)
                    except OSError:
                        shutil.copy2(source, destination)
                else:
                    (tool_bin / name).symlink_to(source)
        runtime_env = dict(base_env)
        if quarantine_file:
            runtime_env["UG_QUARANTINE_FILE"] = quarantine_file
        if recovery:
            runtime_env["UG_QUARANTINE_ONLY"] = "1"
        runtime_paths = [runtime_bin, agent_bin, native_bin, tool_bin]
        if "vscode" in agents:
            # ug finds VS Code through its `code` command on PATH, as for a user.
            runtime_paths.append(agent_commands["vscode"].parent)
        if os.name == "nt":
            system_root = Path(base_env["SYSTEMROOT"])
            # Copilot's shell tool tries pwsh first; Windows PowerShell alone can miss its 40s
            # startup probe. pwsh loads pwsh.dll beside it, so it can't go in tool_bin; expose
            # only a dedicated install dir, never a shared alias dir like WindowsApps.
            pwsh = shutil.which("pwsh", path=base_env.get("PATH"))
            pwsh_dir = Path(pwsh).resolve().parent if pwsh else None
            if "copilot" in agents and pwsh_dir and (pwsh_dir / "pwsh.dll").is_file():
                runtime_paths.append(pwsh_dir)
            runtime_paths.extend(
                [
                    system_root / "System32",
                    system_root / "System32/WindowsPowerShell/v1.0",
                    system_root,
                ]
            )
        else:
            runtime_paths.extend([Path("/usr/bin"), Path("/bin")])
        runtime_env["PATH"] = os.pathsep.join(map(str, runtime_paths))
        report["agents"] = {}
        if "antigravity" in agents:
            # agy requires the literal "true"; "1" leaves background updates enabled.
            runtime_env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        for agent in agents:
            agent_command = agent_commands[agent]
            version = agent_version_output(
                agent,
                run(
                    [agent_command, "--version"],
                    env=runtime_env,
                    timeout=30,
                    probe={"agent": agent, "stage": "before-tests"},
                ),
            )
            expected = getattr(args, f"{agent}_version")
            if not re.search(rf"(?<![\w.]){re.escape(expected)}(?![\w.])", version):
                raise RuntimeError(f"Expected {agent} {expected}, got {version!r}")
            report["agents"][agent] = version

        if args.profile and not args.installation_only:
            # Never select a local profile implicitly. Do not persist auth output.
            with managed_process(
                [
                    binaries["databricks"],
                    "auth",
                    "token",
                    "--host",
                    args.workspace,
                    "--profile",
                    args.profile,
                    "--output",
                    "json",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
            ) as auth:
                auth_stdout, _ = auth.communicate(timeout=30)
            if auth.returncode:
                raise RuntimeError(
                    "Could not obtain a token for the selected profile; log in first."
                )
            bearer = json.loads(auth_stdout).get("access_token", "")
            if not bearer:
                raise RuntimeError("Selected profile returned no access token.")

        if not bearer and not args.profile and not args.installation_only:
            client_id = os.environ.get("DATABRICKS_CLIENT_ID", "").strip()
            client_secret = os.environ.get("DATABRICKS_CLIENT_SECRET", "").strip()
            if client_id and client_secret:
                bearer = mint_m2m_token(args.workspace, client_id, client_secret)

        test_dependencies = ["pytest==9.0.3", "httpx==0.28.1", "pyte==0.8.2", "mcp==2.1.1"]
        test_dependencies.append("pytest-rerunfailures==16.7")
        test_dependencies.append("pexpect==4.9.0" if os.name == "posix" else "pywinpty==3.0.5")
        if "vscode" in agents:
            # Drives VS Code over its DevTools port; needs no Playwright browser download.
            test_dependencies.append("playwright==1.64.1")
        run(
            [
                uv,
                "pip",
                "install",
                "--python",
                test_python,
                "--default-index",
                install_index,
                *test_dependencies,
            ],
        )
        (output / "test-dependencies.txt").write_text(
            run([uv, "pip", "freeze", "--python", test_python]) + "\n"
        )
        package_auth.close()
        install_env = base_env
        runtime_env.update(
            {
                "UG_INTEGRATION_BIN": str(binary),
                "UG_INTEGRATION_RUN_DIR": str(output),
                "UG_INTEGRATION_AGENTS": ",".join(agents),
                "UG_INTEGRATION_SMART_ROUTER_NAME": args.smart_router_name or "",
                "UG_INTEGRATION_CLAUDE_PROVIDER": args.claude_provider,
                "UG_INTEGRATION_CLAUDE_CUSTOM_PROVIDER": args.claude_custom_provider,
                "UG_INTEGRATION_CLAUDE_RELAYED_PROVIDER": args.claude_relayed_provider,
                "UG_INTEGRATION_CLAUDE_FOUNDRY_PROVIDER": args.claude_foundry_provider,
                "UG_INTEGRATION_CLAUDE_FOUNDRY_PROVIDER_MODEL": args.claude_foundry_provider_model,
                "UG_INTEGRATION_CLAUDE_FOUNDRY_PROVIDER_DEFAULT_MODEL": args.claude_foundry_provider_default_model,
                "UG_INTEGRATION_CLAUDE_BEDROCK_PROVIDER": args.claude_bedrock_provider,
                "UG_INTEGRATION_CLAUDE_OAUTH_TOKEN": oauth_token,
                "UG_INTEGRATION_CLAUDE_PROVIDER_MODEL": args.claude_provider_model,
                "UG_INTEGRATION_CLAUDE_CUSTOM_PROVIDER_MODEL": args.claude_custom_provider_model,
                "UG_INTEGRATION_CLAUDE_BEDROCK_ALLOW_ALL_PROVIDER": args.claude_bedrock_allow_all_provider,
                "UG_INTEGRATION_CLAUDE_BEDROCK_ALLOW_ALL_MODEL": args.claude_bedrock_allow_all_model,
                "UG_INTEGRATION_CLAUDE_BEDROCK_MANTLE_PROVIDER": args.claude_bedrock_mantle_provider,
                "UG_INTEGRATION_CLAUDE_BEDROCK_MANTLE_MODEL": args.claude_bedrock_mantle_model,
                "UG_INTEGRATION_CODEX_BEDROCK_RUNTIME_PROVIDER": args.codex_bedrock_runtime_provider,
                "UG_INTEGRATION_CODEX_BEDROCK_RUNTIME_MODEL": args.codex_bedrock_runtime_model,
                "UG_INTEGRATION_CODEX_BEDROCK_MANTLE_PROVIDER": args.codex_bedrock_mantle_provider,
                "UG_INTEGRATION_CODEX_BEDROCK_MANTLE_MODEL": args.codex_bedrock_mantle_model,
                "UG_INTEGRATION_ANTIGRAVITY_PROVIDER": args.antigravity_provider,
                "UG_INTEGRATION_ANTIGRAVITY_PROVIDER_MODELS": args.antigravity_provider_models,
                "UG_INTEGRATION_CODEX_PROVIDER": args.codex_provider,
                "UG_INTEGRATION_CODEX_RELAYED_PROVIDER": args.codex_relayed_provider,
                "UG_INTEGRATION_CODEX_ACCESS_TOKEN": codex_access_token,
                "UG_INTEGRATION_COPILOT_SEAT_PROVIDER": args.copilot_seat_provider,
                "UG_INTEGRATION_COPILOT_SEAT_GITHUB_TOKEN": copilot_seat_github_token,
                "UG_INTEGRATION_COPILOT_APP_LOGIN": copilot_app_login,
                "UG_INTEGRATION_CODEX_CUSTOM_PROVIDER": args.codex_custom_provider,
                "UG_INTEGRATION_CODEX_PROVIDER_MODEL": args.codex_provider_model,
                "UG_INTEGRATION_CODEX_CUSTOM_PROVIDER_MODEL": args.codex_custom_provider_model,
                "UG_INTEGRATION_CODEX_AZURE_PROVIDER": args.codex_azure_provider,
                "UG_INTEGRATION_CODEX_AZURE_PROVIDER_MODEL": args.codex_azure_provider_model,
                "UG_INTEGRATION_CODEX_FOUNDRY_PROVIDER": args.codex_foundry_provider,
                "UG_INTEGRATION_CODEX_FOUNDRY_PROVIDER_MODEL": args.codex_foundry_provider_model,
                "UG_INTEGRATION_PARENT_SCHEMA": args.parent_schema,
                "UG_INTEGRATION_CLAUDE_PARENT_MODEL": args.claude_parent_model,
                "UG_INTEGRATION_CODEX_PARENT_MODEL": args.codex_parent_model,
                "UCODE_TEST_WORKSPACE": args.workspace or "",
                "UCODE_TEST_CODEX_ROUTING_FIXTURE": os.environ.get(
                    "UCODE_TEST_CODEX_ROUTING_FIXTURE", ""
                ),
                # The macOS desktop job pins the ChatGPT app by SHA; its journey asserts it
                # drives exactly that build. Unset for harness-latest, which installs the
                # newest appcast build instead.
                "CHATGPT_APP_VERSION": os.environ.get("CHATGPT_APP_VERSION", ""),
                "DATABRICKS_BEARER": bearer,
                "UCODE_TEST_SECOND_WORKSPACE": args.second_workspace or "",
                "DATABRICKS_SECOND_BEARER": second_bearer,
                "UG_INTEGRATION_WAREHOUSE_ID": args.warehouse_id or "",
                # CI splits one lane into balanced shards; the suite's conftest keeps only this
                # shard's cases and writes the report the coverage proof reads.
                "UG_LIVE_SHARD": args.test_shard or "",
                "UG_LIVE_SHARD_LANE": args.shard_lane or "",
                "UG_LIVE_SHARD_REPORT": str(output / "shard-report.json"),
            }
        )
        for agent in agents:
            # VS Code takes no model override: its CUJs pick the pinned test models in the picker.
            runtime_env[f"UG_INTEGRATION_{agent.upper()}_MODEL"] = (
                getattr(args, f"{agent}_model", None) or ""
            )
        suite = ROOT / "tests/integration"
        suite_hash = hashlib.sha256()
        for path in [Path(__file__), *sorted(suite.rglob("*.py")), suite / "pytest.ini"]:
            suite_hash.update(str(path.relative_to(ROOT)).encode() + b"\0" + path.read_bytes())
        report["suite_sha256"] = suite_hash.hexdigest()
        extra = args.pytest_args
        report["pytest_args"] = extra
        manifest.write_text(redact(json.dumps(report, indent=2)) + "\n")
        print("Running integration tests against the installed package.", flush=True)
        test_targets = integration_test_targets(
            suite,
            agents,
            platform_name=os.name,
            desktop_app=args.desktop_app,
            installation_only=args.installation_only,
            headless_only=args.headless_only,
        )
        if args.tests_file:
            test_targets = selected_test_ids(args.tests_file, suite)
        with managed_process(
            [
                test_python,
                "-m",
                "pytest",
                "-c",
                suite / "pytest.ini",
                f"--confcutdir={suite}",
                *test_targets,
                "-v",
                "-o",
                f"cache_dir={output / 'pytest-cache'}",
                f"--junitxml={output / 'junit.xml'}",
                *extra,
            ],
            env=runtime_env,
            cwd=output,
            stdin=subprocess.DEVNULL,
            interrupt=True,
        ) as result:
            result.wait(timeout=3600)
        exitcode = result.returncode
        post_test_started = time.monotonic()
        junit = output / "junit.xml"
        if junit.is_file():
            suites = ET.parse(junit).getroot().iter("testsuite")
            totals = dict.fromkeys(("tests", "failures", "errors", "skipped"), 0)
            for suite_result in suites:
                for key in totals:
                    totals[key] += int(suite_result.get(key, "0"))
            report["results"] = totals
            quarantined = require_only_quarantine_skips(junit, totals["skipped"], recovery=recovery)
            report["results"]["quarantined"] = quarantined
            report["results"]["all_quarantined"] = check_test_execution(
                totals, quarantined, exitcode
            )
            if args.headless_only and not args.tests_file and totals["tests"] != len(agents):
                raise RuntimeError(
                    f"Expected {len(agents)} headless integration tests, "
                    f"but {totals['tests']} executed; see junit.xml."
                )
        elif not exitcode:
            raise RuntimeError("Pytest returned success without a test report.")
        # A bootstrap/update path must not silently alter the selected agent version.
        for agent in agents:
            after = agent_version_output(
                agent,
                run(
                    [agent_commands[agent], "--version"],
                    env=runtime_env,
                    timeout=30,
                    probe={"agent": agent, "stage": "after-tests"},
                ),
            )
            if after != report["agents"][agent]:
                raise RuntimeError(f"{agent} changed version during the suite: {after}")
    except KeyboardInterrupt:
        report["error"] = "Integration run interrupted."
        exitcode = 130
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        report["error"] = redact(str(exc))
        print(report["error"], file=sys.stderr)
        exitcode = 1
    finally:
        package_auth.close()
        if post_test_started is not None:
            report["post_test_seconds"] = time.monotonic() - post_test_started
        report["exitcode"] = exitcode
        manifest.write_text(redact(json.dumps(report, indent=2)) + "\n")
        print(f"Integration results: {output}", flush=True)
    return exitcode


if __name__ == "__main__":
    raise SystemExit(main())
