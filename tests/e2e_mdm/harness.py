"""Side-effect-free helpers for the MDM E2E suite.

Everything here is pure: config parsing and validation, secret redaction, the exact
command shapes for the provisioning/uninstall scripts and the ephemeral standard
user, the marked-block counters the rc/profile assertions use, and the per-OS
managed-path tables mirrored from ``scripts/mdm/*`` and
``src/ucode/published_agent_config.py``. The live conftest turns these into real
processes; unit tests in ``tests/test_e2e_mdm_harness.py`` pin every contract here
without touching a host.
"""

from __future__ import annotations

import re
import shlex
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

REPO = Path(__file__).resolve().parents[2]
OPT_IN_ENV = "UG_MDM_E2E"
REDACTED = "<redacted>"
WINDOWS_SHELLS = ("powershell.exe", "pwsh.exe")
# The M2M OAuth scope the integration runner uses for inference-capable tokens
# (scripts/run_integration.py mint_m2m_token); a read-only scope rejects inference.
M2M_SCOPE = "all-apis"

ENV_WORKSPACE = "MDM_E2E_WORKSPACE"
ENV_PROVISION_CLIENT_ID = "MDM_E2E_PROVISION_CLIENT_ID"
ENV_PROVISION_CLIENT_SECRET = "MDM_E2E_PROVISION_CLIENT_SECRET"
ENV_UG_REF = "MDM_E2E_UG_REF"
ENV_CALLER_CLIENT_ID = "MDM_E2E_CALLER_CLIENT_ID"
ENV_CALLER_CLIENT_SECRET = "MDM_E2E_CALLER_CLIENT_SECRET"
ENV_CALLER_BEARER = "MDM_E2E_CALLER_BEARER"
ENV_TEST_GROUP = "MDM_E2E_TEST_GROUP"
ENV_TEST_PRINCIPAL = "MDM_E2E_TEST_PRINCIPAL"
ENV_WINDOWS_SYSTEM_CONTEXT = "MDM_E2E_WINDOWS_SYSTEM_CONTEXT"
ENV_WINDOWS_SHELL = "MDM_E2E_WINDOWS_SHELL"
ENV_ARTIFACT_DIR = "MDM_E2E_ARTIFACT_DIR"
DEFAULT_ARTIFACT_DIR = "mdm-e2e-artifacts"
DEFAULT_UG_REF = "main"

# Secret-valued environment keys; their values are never printed or archived.
SECRET_ENV_KEYS = (
    ENV_PROVISION_CLIENT_SECRET,
    ENV_CALLER_CLIENT_SECRET,
    ENV_CALLER_BEARER,
    "DATABRICKS_CLIENT_SECRET",
    "DATABRICKS_BEARER",
)


class ConfigError(ValueError):
    """A required MDM E2E input is missing or invalid."""


@dataclass(frozen=True)
class E2EConfig:
    """Validated inputs for one MDM E2E run (see tests/e2e_mdm/README.md)."""

    workspace: str
    provision_client_id: str
    provision_client_secret: str
    ug_ref: str = DEFAULT_UG_REF
    caller_client_id: str | None = None
    caller_client_secret: str | None = None
    caller_bearer: str | None = None
    test_group: str | None = None
    test_principal: str | None = None
    windows_system_context: bool = False
    windows_shell: str = "powershell.exe"
    artifact_dir: str = DEFAULT_ARTIFACT_DIR

    @property
    def caller_credentials_set(self) -> bool:
        return bool(self.caller_bearer or (self.caller_client_id and self.caller_client_secret))

    def secret_values(self) -> tuple[str, ...]:
        return tuple(
            value
            for value in (
                self.provision_client_secret,
                self.caller_client_secret,
                self.caller_bearer,
            )
            if value
        )


def _required(env: Mapping[str, str], name: str) -> str:
    value = (env.get(name) or "").strip()
    if not value:
        raise ConfigError(f"Set {name} to run the MDM E2E suite.")
    return value


def _optional(env: Mapping[str, str], name: str) -> str | None:
    value = (env.get(name) or "").strip()
    return value or None


def load_config(env: Mapping[str, str]) -> E2EConfig:
    """Parse and validate the suite's environment; ``ConfigError`` names the bad input."""
    workspace = _required(env, ENV_WORKSPACE)
    if workspace.startswith("http://"):
        raise ConfigError(f"{ENV_WORKSPACE} must start with https://, not http://.")
    if not workspace.startswith("https://"):
        raise ConfigError(f"{ENV_WORKSPACE} must be an https:// workspace URL.")
    caller_bearer = _optional(env, ENV_CALLER_BEARER)
    caller_id = _optional(env, ENV_CALLER_CLIENT_ID)
    caller_secret = _optional(env, ENV_CALLER_CLIENT_SECRET)
    if caller_bearer and (caller_id or caller_secret):
        raise ConfigError(
            f"Set either {ENV_CALLER_BEARER} or {ENV_CALLER_CLIENT_ID}+"
            f"{ENV_CALLER_CLIENT_SECRET}, not both."
        )
    if caller_id and not caller_secret:
        raise ConfigError(
            f"{ENV_CALLER_CLIENT_ID} needs {ENV_CALLER_CLIENT_SECRET} to mint a caller token."
        )
    if caller_secret and not caller_id:
        raise ConfigError(
            f"{ENV_CALLER_CLIENT_SECRET} needs {ENV_CALLER_CLIENT_ID} to mint a caller token."
        )
    shell = _optional(env, ENV_WINDOWS_SHELL) or "powershell.exe"
    if shell not in WINDOWS_SHELLS:
        raise ConfigError(
            f"{ENV_WINDOWS_SHELL} must be one of {', '.join(WINDOWS_SHELLS)}, not {shell!r}."
        )
    system_context = (env.get(ENV_WINDOWS_SYSTEM_CONTEXT) or "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    return E2EConfig(
        workspace=workspace.rstrip("/"),
        provision_client_id=_required(env, ENV_PROVISION_CLIENT_ID),
        provision_client_secret=_required(env, ENV_PROVISION_CLIENT_SECRET),
        ug_ref=_optional(env, ENV_UG_REF) or DEFAULT_UG_REF,
        caller_client_id=caller_id,
        caller_client_secret=caller_secret,
        caller_bearer=caller_bearer,
        test_group=_optional(env, ENV_TEST_GROUP),
        # Lets CI reuse the caller's client id as the override principal without a second input.
        test_principal=_optional(env, ENV_TEST_PRINCIPAL) or caller_id,
        windows_system_context=system_context,
        windows_shell=shell,
        artifact_dir=_optional(env, ENV_ARTIFACT_DIR) or DEFAULT_ARTIFACT_DIR,
    )


# --- Redaction: no credential value ever reaches a transcript or artifact. -------------------


def remember_secret(value: str | None) -> str | None:
    """Register a live secret value so every artifact writer redacts it."""
    if value:
        _KNOWN_SECRETS.add(value)
    return value


_KNOWN_SECRETS: set[str] = set()


def known_secrets(env: Mapping[str, str] | None = None) -> frozenset[str]:
    """Every secret value to redact: remembered ones plus the env's secret keys."""
    secrets = set(_KNOWN_SECRETS)
    if env is not None:
        for name in SECRET_ENV_KEYS:
            value = env.get(name) or ""
            if value:
                secrets.add(value)
    return frozenset(secrets)


def redact(text: str, secrets) -> str:
    """Replace each secret value (longest first, so prefixes cannot shield one)."""
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return text


def artifact_text(text: str, secrets, limit: int = 16_000) -> str:
    """A bounded, redacted transcript tail safe to write under the artifact dir."""
    return redact(text[-limit:], secrets) if len(text) > limit else redact(text, secrets)


def sanitized_environment(env: Mapping[str, str]) -> dict[str, str]:
    """An environment mapping whose secret values are redacted, for artifacts only."""
    return {name: redact(value, known_secrets(env)) for name, value in env.items()}


# --- Commands: exact shapes for the real scripts and the ephemeral standard user. -------------


class Command(NamedTuple):
    """One process to run: argv plus per-call environment overrides."""

    argv: tuple[str, ...]
    env: Mapping[str, str] = {}

    def display(self, secrets=()) -> str:
        """The command as it may appear in logs: secrets redacted, env keys named."""
        rendered = " ".join(shlex.quote(redact(part, secrets)) for part in self.argv)
        if self.env:
            names = ",".join(sorted(self.env))
            rendered = f"env [{names}] {rendered}"
        return rendered


def _override_positionals(principal: str | None, group: str | None) -> tuple[str, ...]:
    """The Jamf-style $7 (principal) and $8 (groups) positionals; both is the scripts'
    own rejected input, so the negative-validation stage passes it through unchanged."""
    return tuple(part for part in (principal, group) if part)


def macos_provision_command(
    repo: Path,
    workspace: str,
    client_id: str,
    client_secret: str,
    *,
    principal: str | None = None,
    group: str | None = None,
    ug_ref: str | None = None,
) -> Command:
    """`scripts/mdm/macos-provision.sh` as Jamf invokes it: $4-$6 required, $7/$8 overrides."""
    script = repo / "scripts" / "mdm" / "macos-provision.sh"
    argv = (
        "bash",
        str(script),
        "-",
        "-",
        "-",
        workspace.rstrip("/"),
        client_id,
        client_secret,
        *_override_positionals(principal, group),
    )
    env = {"UG_REF": ug_ref} if ug_ref else {}
    return Command(argv, env)


def linux_provision_command(
    repo: Path,
    workspace: str,
    client_id: str,
    client_secret: str,
    *,
    principal: str | None = None,
    group: str | None = None,
    ug_ref: str | None = None,
) -> Command:
    """`scripts/mdm/linux-provision.sh`; same positional contract as the macOS script."""
    script = repo / "scripts" / "mdm" / "linux-provision.sh"
    argv = (
        "bash",
        str(script),
        "-",
        "-",
        "-",
        workspace.rstrip("/"),
        client_id,
        client_secret,
        *_override_positionals(principal, group),
    )
    env = {"UG_REF": ug_ref} if ug_ref else {}
    return Command(argv, env)


def windows_provision_command(
    repo: Path,
    *,
    workspace: str | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
    principal: str | None = None,
    group: str | None = None,
    ug_ref: str | None = None,
    uninstall: bool = False,
    override_via_env: bool = False,
    shell: str = "powershell.exe",
) -> Command:
    """`scripts/mdm/windows-provision.ps1`: credentials ride the environment the script's
    parameters default to, never argv; overrides go as -Principal/-Group flags or, with
    ``override_via_env``, through the UG_PRINCIPAL/UG_GROUPS fallback."""
    if shell not in WINDOWS_SHELLS:
        raise ConfigError(f"Windows shell must be one of {WINDOWS_SHELLS}, not {shell!r}.")
    script = repo / "scripts" / "mdm" / "windows-provision.ps1"
    argv: list[str] = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
    if uninstall:
        argv.append("-Uninstall")
    env: dict[str, str] = {}
    if workspace:
        env["DATABRICKS_HOST"] = workspace.rstrip("/")
    if client_id:
        env["DATABRICKS_CLIENT_ID"] = client_id
    if client_secret:
        env["DATABRICKS_CLIENT_SECRET"] = client_secret
    if ug_ref:
        env["UG_REF"] = ug_ref
    if override_via_env:
        if principal:
            env["UG_PRINCIPAL"] = principal
        if group:
            env["UG_GROUPS"] = group
    else:
        if principal:
            argv += ["-Principal", principal]
        if group:
            argv += ["-Group", group]
    return Command(tuple(argv), env)


def macos_uninstall_command(
    repo: Path, *, all_users: bool = False, dry_run: bool = False, remove_mdm_tools: bool = False
) -> Command:
    """`scripts/uninstall/macos-uninstall.sh` with its option flags."""
    script = repo / "scripts" / "uninstall" / "macos-uninstall.sh"
    return Command(("bash", str(script), *_uninstall_flags(all_users, dry_run, remove_mdm_tools)))


def linux_uninstall_command(
    repo: Path, *, all_users: bool = False, dry_run: bool = False, remove_mdm_tools: bool = False
) -> Command:
    """`scripts/uninstall/linux-uninstall.sh` with its option flags."""
    script = repo / "scripts" / "uninstall" / "linux-uninstall.sh"
    return Command(("bash", str(script), *_uninstall_flags(all_users, dry_run, remove_mdm_tools)))


def _uninstall_flags(all_users: bool, dry_run: bool, remove_mdm_tools: bool) -> tuple[str, ...]:
    flags = []
    if dry_run:
        flags.append("--dry-run")
    if remove_mdm_tools:
        flags.append("--remove-mdm-tools")
    if all_users:
        flags.append("--all-users")
    return tuple(flags)


def windows_uninstall_command(
    repo: Path,
    *,
    all_users: bool = False,
    dry_run: bool = False,
    remove_mdm_tools: bool = False,
    prefix: str | None = None,
    shell: str = "powershell.exe",
) -> Command:
    """`scripts/uninstall/windows-uninstall.ps1` with its switch parameters."""
    if shell not in WINDOWS_SHELLS:
        raise ConfigError(f"Windows shell must be one of {WINDOWS_SHELLS}, not {shell!r}.")
    script = repo / "scripts" / "uninstall" / "windows-uninstall.ps1"
    argv = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
    if dry_run:
        argv.append("-DryRun")
    if remove_mdm_tools:
        argv.append("-RemoveMdmTools")
    if all_users:
        argv.append("-AllUsers")
    if prefix:
        argv += ["-Prefix", prefix]
    return Command(tuple(argv), {})


def windows_provision_uninstall_command(repo: Path, *, shell: str = "powershell.exe") -> Command:
    """`windows-provision.ps1 -Uninstall`: reverts and removes the deployment, verifying
    shared Git and the LocalMachine execution policy are preserved."""
    return windows_provision_command(repo, uninstall=True, shell=shell)


def create_standard_user_command(os_name: str, name: str, password: str | None = None) -> Command:
    """Create the ephemeral unprivileged local account the launch stage runs as."""
    if os_name == "linux":
        return Command(("useradd", "--create-home", "--shell", "/bin/bash", name))
    if os_name == "macos":
        if not password:
            raise ConfigError("macOS standard users need a password for sysadminctl.")
        return Command(("sysadminctl", "-addUser", name, "-password", password))
    if os_name == "windows":
        if not password:
            raise ConfigError("Windows standard users need a password for net user.")
        return Command(("net", "user", name, password, "/add"))
    raise ConfigError(f"Unsupported OS for a standard user: {os_name!r}.")


def delete_standard_user_command(os_name: str, name: str) -> Command:
    """Remove the ephemeral account; the home/profile goes with it."""
    if os_name == "linux":
        return Command(("userdel", "--remove", name))
    if os_name == "macos":
        return Command(("sysadminctl", "-deleteUser", name))
    if os_name == "windows":
        return Command(("net", "user", name, "/delete"))
    raise ConfigError(f"Unsupported OS for a standard user: {os_name!r}.")


def shell_env_file_lines(env: Mapping[str, str]) -> str:
    """A 0600 file the standard user's login shell sources: exports each variable."""
    return "".join(
        f"export {name}={shlex.quote(value)}\n" for name, value in sorted(env.items()) if value
    )


def standard_user_shell_command(os_name: str, user: str, env_file: str, command: str) -> Command:
    """Run ``command`` inside the standard user's fresh interactive login shell, after
    sourcing the per-run env file (macOS `zsh -ilc`, Linux `bash -ilc`). The shell is
    interactive so the MDM-written system rc/profile aliases and functions load."""
    sourced = f'. "{env_file}"; {command}'
    if os_name == "linux":
        return Command(("/usr/sbin/runuser", "-u", user, "--", "bash", "-ilc", sourced))
    if os_name == "macos":
        return Command(("sudo", "-n", "-H", "-u", user, "/bin/zsh", "-ilc", sourced))
    raise ConfigError(f"Unix standard-user shells need linux or macos, not {os_name!r}.")


def windows_standard_user_script(
    env: Mapping[str, str], shell: str, command: str, result_path: str
) -> str:
    """The per-run runner a Windows scheduled task executes as the standard user: sets the
    per-call environment (secrets never appear in argv), invokes the target shell so the
    machine profile's claude/codex functions load, records the exit code and output, and
    always deletes nothing else. The conftest deletes the ACL-restricted scratch dir."""
    if shell not in WINDOWS_SHELLS:
        raise ConfigError(f"Windows shell must be one of {WINDOWS_SHELLS}, not {shell!r}.")
    set_env = "\n".join(
        f"$env:{name} = {ps_single_quote(value)}" for name, value in sorted(env.items()) if value
    )
    return f"""$ErrorActionPreference = 'Continue'
{set_env}
$output = & {shell} -Command {ps_single_quote(command)} 2>&1 | Out-String
$code = if ($LASTEXITCODE -ne $null) {{ $LASTEXITCODE }} else {{ 0 }}
Set-Content -LiteralPath {ps_single_quote(result_path)} -Value ($code.ToString() + "`n" + $output)
exit $code
"""


def ps_single_quote(value: str) -> str:
    """A single-quoted PowerShell string literal; embedded quotes are doubled."""
    return "'" + value.replace("'", "''") + "'"


def windows_scheduled_task_register_command(task_name: str, script_path: str, user: str) -> Command:
    """Register and start a one-shot scheduled task running as the standard user with an
    S4U logon (no password anywhere) and a Limited token, like windows-uninstall.ps1."""
    script = (
        f"$action = New-ScheduledTaskAction -Execute 'powershell.exe' "
        f"-Argument '-NoProfile -ExecutionPolicy Bypass -File {ps_single_quote(script_path)}'; "
        f"$principal = New-ScheduledTaskPrincipal -UserId {ps_single_quote(user)} "
        f"-LogonType S4U -RunLevel Limited; "
        f"$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 10); "
        f"Register-ScheduledTask -TaskName {ps_single_quote(task_name)} -Action $action "
        f"-Principal $principal -Settings $settings -Force | Out-Null; "
        f"Start-ScheduledTask -TaskName {ps_single_quote(task_name)}"
    )
    return Command(("powershell.exe", "-NoProfile", "-Command", script))


def windows_scheduled_task_result_command(task_name: str) -> Command:
    """The task's state and last result, so the runner can wait for completion."""
    script = (
        f"$state = (Get-ScheduledTask -TaskName {ps_single_quote(task_name)}).State; "
        f"$info = Get-ScheduledTaskInfo -TaskName {ps_single_quote(task_name)}; "
        f"Write-Output ($state.ToString() + ' ' + $info.LastTaskResult.ToString())"
    )
    return Command(("powershell.exe", "-NoProfile", "-Command", script))


def windows_scheduled_task_delete_command(task_name: str) -> Command:
    return Command(
        (
            "powershell.exe",
            "-NoProfile",
            "-Command",
            f"Unregister-ScheduledTask -TaskName {ps_single_quote(task_name)} -Confirm:$false -ErrorAction SilentlyContinue",
        )
    )


# --- Marked blocks: exactly one `# BEGIN/# END unity-gateway` pair per managed rc file. --------


class MarkedBlocks(NamedTuple):
    """Line-anchored marker counts; healthy managed files have begin == end."""

    begin: int
    end: int

    @property
    def balanced(self) -> bool:
        return self.begin == self.end


_BEGIN_MARKER = re.compile(r"(?m)^# BEGIN unity-gateway")
_END_MARKER = re.compile(r"(?m)^# END unity-gateway")


def count_marked_blocks(text: str) -> MarkedBlocks:
    """Count the managed markers at the start of a line. Matches both the Unix
    ``# BEGIN unity-gateway (managed by MDM)`` and the bare Windows ``# BEGIN
    unity-gateway`` forms, with LF or CRLF line endings, and rejects indented
    markers (the `^` anchor holds column 0, like the scripts' sed/regex edits)."""
    return MarkedBlocks(len(_BEGIN_MARKER.findall(text)), len(_END_MARKER.findall(text)))


# --- Per-OS managed paths and system rc/profile tables. ---------------------------------------

# The system rc files the provisioning scripts rewrite (scripts/mdm/linux-provision.sh and
# macos-provision.sh). Present files get exactly one marked block.
SYSTEM_RCS = {
    "linux": ("/etc/bash.bashrc", "/etc/bashrc", "/etc/zsh/zshrc", "/etc/zshrc"),
    "macos": ("/etc/zshrc", "/etc/bashrc"),
}

# Windows machine-wide PowerShell profiles (scripts/mdm/windows-provision.ps1): 5.1 always,
# PowerShell 7 only when installed.
WINDOWS_POWERSHELL_5_PROFILE = r"{system_root}\System32\WindowsPowerShell\v1.0\profile.ps1"
WINDOWS_POWERSHELL_7_PROFILE = r"{program_files}\PowerShell\7\profile.ps1"

# Shared install roots (scripts/mdm/*): binaries outside any root/SYSTEM home.
UNIX_PREFIX = "/usr/local/unity-gateway"
UNIX_SHARED_BIN = "/usr/local/bin"
UNIX_SHARED_BINARIES = ("ug", "databricks", "node", "npm", "claude", "codex")
WINDOWS_PREFIX = r"{program_files}\UnityGateway"


def os_name(platform: str | None = None) -> str:
    """Map a ``sys.platform`` value onto the suite's OS names."""
    value = (platform if platform is not None else sys.platform).lower()
    if value.startswith("linux"):
        return "linux"
    if value == "darwin":
        return "macos"
    if value.startswith("win"):
        return "windows"
    raise ConfigError(f"Unsupported host platform for MDM E2E: {value!r}.")


def windows_profile_paths(system_root: str, program_files: str) -> tuple[str, ...]:
    """The machine-wide profile.ps1 files Windows provisioning rewrites."""
    return (
        WINDOWS_POWERSHELL_5_PROFILE.format(system_root=system_root),
        WINDOWS_POWERSHELL_7_PROFILE.format(program_files=program_files),
    )


def managed_paths(os_kind: str) -> dict[str, str]:
    """The machine-wide UG-owned files a managed run writes or removes, per OS, from
    ``src/ucode/managed_files.py``/``published_agent_config.py``."""
    if os_kind == "linux":
        return {
            "policy": "/etc/unitygateway/managed-settings.json",
            "agents_state": "/etc/unitygateway/agents-state.json",
            "claude_managed_settings": "/etc/claude-code/managed-settings.json",
            "codex_requirements": "/etc/codex/requirements.toml",
            "codex_managed_config": "/etc/codex/managed_config.toml",
            "codex_system_config": "/etc/codex/config.toml",
            "codex_model_catalog": "/etc/codex/ug-model-catalog.json",
            "claude_plugins": "/etc/claude-code/ucode-plugins",
        }
    if os_kind == "macos":
        return {
            "policy": "/etc/unitygateway/managed-settings.json",
            "agents_state": "/etc/unitygateway/agents-state.json",
            "claude_managed_settings": "/Library/Application Support/ClaudeCode/managed-settings.json",
            "codex_requirements": "/etc/codex/requirements.toml",
            "codex_managed_config": "/etc/codex/managed_config.toml",
            "codex_system_config": "/etc/codex/config.toml",
            "codex_model_catalog": "/etc/codex/ug-model-catalog.json",
            "claude_plugins": "/Library/Application Support/ClaudeCode/ucode-plugins",
        }
    raise ConfigError(f"POSIX managed paths need linux or macos, not {os_kind!r}.")


def windows_managed_paths(program_files: str, program_data: str) -> dict[str, str]:
    """The Windows machine-wide UG-owned files, with their env-derived roots."""
    return {
        "policy": rf"{program_data}\UnityGateway\managed-settings.json",
        "agents_state": rf"{program_data}\UnityGateway\agents-state.json",
        "claude_managed_settings": rf"{program_files}\ClaudeCode\managed-settings.json",
        "codex_requirements": rf"{program_data}\OpenAI\Codex\requirements.toml",
        "codex_system_config": rf"{program_data}\OpenAI\Codex\config.toml",
        "codex_managed_config": rf"{program_data}\OpenAI\Codex\managed_config.toml",
        "codex_model_catalog": rf"{program_data}\OpenAI\Codex\ug-model-catalog.json",
        "claude_plugins": rf"{program_files}\ClaudeCode\ucode-plugins",
    }


def windows_shared_paths(program_files: str) -> dict[str, str]:
    """The shared Windows deployment paths outside any profile home."""
    prefix = WINDOWS_PREFIX.format(program_files=program_files)
    return {
        "prefix": prefix,
        "bin": rf"{prefix}\bin",
        "node": rf"{prefix}\node",
        "npm": rf"{prefix}\npm",
        "provisioned": rf"{prefix}\provisioned.json",
    }
