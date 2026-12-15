"""Manage UG's dedicated Claude Desktop profile and its shared metadata entry."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ucode.agents.desktop import claude_config as desktop_config
from ucode.agents.desktop import claude_state as desktop_state
from ucode.agents.desktop.claude_config import (
    META_FILENAME,
    PROFILE_ID,
    PROFILE_NAME,
    ClaudeDesktopConflictError,
    ClaudeDesktopError,
    ClaudeDesktopUnavailableError,
    ClaudeDesktopUnsupportedError,
    render_profile,
)
from ucode.agents.desktop.claude_state import STATE_FILENAME
from ucode.config_io import APP_DIR
from ucode.os_compatibility import subprocess_cross_os
from ucode.os_compatibility.system_cross_os import windows_system32_dir
from ucode.workspace import selector_headers, workspace_headers

__all__ = [
    "STATE_FILENAME",
    "META_FILENAME",
    "PROFILE_NAME",
    "PROFILE_ID",
    "ClaudeDesktopConflictError",
    "ClaudeDesktopError",
    "ClaudeDesktopUnavailableError",
    "ClaudeDesktopUnsupportedError",
    "ConfigureResult",
    "RevertResult",
    "can_initialize_claude_desktop_directory",
    "claude_desktop_directory",
    "claude_desktop_root_directory",
    "configure_claude_desktop",
    "desktop_mcp_configuration",
    "active_gateway_profile",
    "render_profile",
    "revert_claude_desktop",
]

_UG_OWNED_PROFILE_PREFIXES = (
    "inference",
    "model",
    "defaultmodel",
    "managed",
    "otlp",
    "bootstrap",
    "organization",
    "deployment",
)
_UG_OWNED_PROFILE_FIELDS = frozenset({"comment", "orgpluginsettings"})


@dataclass(frozen=True)
class ConfigureResult:
    """Result of applying the Unity Gateway profile."""

    profile_id: str
    profile_path: Path
    metadata_path: Path
    changed: bool


@dataclass(frozen=True)
class RevertResult:
    """Result of removing the dedicated Unity Gateway profile."""

    profile_id: str | None
    changed: bool


@dataclass(frozen=True)
class _Paths:
    directory: Path
    metadata: Path
    state: Path
    lock: Path
    otel_helper: Path


def claude_desktop_root_directory(
    *, home: Path | str | None = None, platform: str | None = None
) -> Path | None:
    """Return the documented Claude-3p application-data root."""

    platform_name = (platform if platform is not None else sys.platform).lower()
    if platform_name not in ("darwin", "win32", "linux"):
        return None
    home_path = Path(home) if home is not None else Path.home()
    if platform_name == "darwin":
        return home_path / "Library" / "Application Support" / "Claude-3p"
    if platform_name == "linux":
        return home_path / ".config" / "Claude-3p"
    local_app_data = os.environ.get("LOCALAPPDATA")
    return (
        Path(local_app_data) if local_app_data else home_path / "AppData" / "Local"
    ) / "Claude-3p"


def claude_desktop_directory(
    *, home: Path | str | None = None, platform: str | None = None
) -> Path | None:
    """Return the native configLibrary store for UUID profiles and metadata."""

    root = claude_desktop_root_directory(home=home, platform=platform)
    return root / "configLibrary" if root is not None else None


def configure_claude_desktop(
    *,
    model_ids: Sequence[str],
    base_url: str,
    helper_command: str | Path,
    helper_args: Sequence[str],
    model_id_to_display_name: Mapping[str, str] | None = None,
    model_id_to_behaves_as: Mapping[str, str] | None = None,
    custom_headers: Mapping[str, str] | None = None,
    otel_endpoint: str | None = None,
    otel_headers_command: Sequence[str] = (),
    state_path: Path | str | None = None,
    profile_key: str | None = None,
) -> ConfigureResult:
    """Refresh UG-owned profile values while retaining local Desktop preferences."""

    paths = _resolve_paths(state_path=state_path)
    rendered = render_profile(
        model_ids=model_ids,
        model_id_to_display_name=model_id_to_display_name,
        model_id_to_behaves_as=model_id_to_behaves_as,
        base_url=base_url,
        helper_command=helper_command,
        helper_args=helper_args,
        custom_headers=custom_headers,
        otel_endpoint=otel_endpoint,
        otel_headers_helper=paths.otel_helper,
    )
    otel_helper = (
        desktop_config.render_otel_helper(
            otel_headers_command, windows=sys.platform == "win32"
        ).encode("utf-8")
        if otel_endpoint
        else None
    )
    profile_path = paths.directory / f"{PROFILE_ID}.json"
    with desktop_config.locked(paths.lock):
        profile_before = desktop_config.read_optional_bytes(profile_path)
        if profile_before is not None:
            try:
                previous = desktop_config.parse_object(
                    profile_before, profile_path, "Claude Desktop profile"
                )
            except ClaudeDesktopConflictError:
                previous = {}
            for key, value in previous.items():
                if not _is_ug_owned_profile_field(key, rendered):
                    rendered[key] = value
            if (
                previous.get("inferenceGatewayBaseUrl") == rendered["inferenceGatewayBaseUrl"]
                and _workspace_selectors(previous) == _workspace_selectors(rendered)
                and isinstance(previous.get("managedMcpServers"), list)
            ):
                rendered["managedMcpServers"] = previous["managedMcpServers"]
            if "coworkEgressAllowedHosts" in previous:
                allowed_hosts = previous["coworkEgressAllowedHosts"]
                if not isinstance(allowed_hosts, list) or any(
                    not isinstance(host, str) for host in allowed_hosts
                ):
                    raise ClaudeDesktopConflictError(
                        "Claude Desktop coworkEgressAllowedHosts must be a list of strings; "
                        "refusing to overwrite the profile."
                    )
                rendered["coworkEgressAllowedHosts"] = list(allowed_hosts)
        metadata_before = desktop_config.read_optional_bytes(paths.metadata)
        state_before = desktop_config.read_optional_bytes(paths.state)
        metadata = desktop_config.validate_metadata(
            desktop_config.parse_object(metadata_before, paths.metadata, "Claude Desktop metadata")
            if metadata_before is not None
            else {"entries": []},
            paths.metadata,
        )
        prior_applied = (
            desktop_state.previous_selection(state_before, paths.state)
            if metadata.get("appliedId") == PROFILE_ID
            else metadata.get("appliedId")
        )
        changed = desktop_config.write_configuration(
            [
                (
                    paths.otel_helper,
                    desktop_config.read_optional_bytes(paths.otel_helper),
                    otel_helper,
                    0o700,
                ),
                (profile_path, profile_before, _serialize_json(rendered, profile_before), 0o600),
                (
                    paths.metadata,
                    metadata_before,
                    _serialize_json(
                        desktop_state.apply_metadata(metadata, profile_key=profile_key),
                        metadata_before,
                    ),
                    0o600,
                ),
                (
                    paths.state,
                    state_before,
                    _serialize_json({"prior_applied": prior_applied}, state_before),
                    0o600,
                ),
            ]
        )
        return ConfigureResult(
            profile_id=PROFILE_ID,
            profile_path=profile_path,
            metadata_path=paths.metadata,
            changed=changed,
        )


def _is_ug_owned_profile_field(key: str, rendered: Mapping[str, object]) -> bool:
    normalized_key = key.casefold().replace("_", "").replace("-", "")
    if (
        key in rendered
        or normalized_key in _UG_OWNED_PROFILE_FIELDS
        or normalized_key == "managedmcpservers"
    ):
        return True
    if normalized_key == "allowedworkspacefolders":
        return False
    if normalized_key == "egressproxyurl":
        return False
    if normalized_key.startswith(_UG_OWNED_PROFILE_PREFIXES):
        return True
    return any(
        marker in normalized_key
        for marker in (
            "workspace",
            "model",
            "mcpserver",
            "credential",
            "apikey",
            "token",
            "secret",
            "auth",
            "url",
            "endpoint",
        )
    )


def revert_claude_desktop(*, state_path: Path | str | None = None) -> RevertResult:
    """Delete UG's reserved profile and registration, preserving unrelated profiles."""

    directory = claude_desktop_directory()
    if directory is None:
        return RevertResult(profile_id=None, changed=False)
    paths = _resolve_paths(state_path=state_path, initialize=False)
    if not any(path.exists() for path in (paths.directory, paths.state, paths.otel_helper)):
        return RevertResult(profile_id=None, changed=False)
    profile_path = paths.directory / f"{PROFILE_ID}.json"
    with desktop_config.locked(paths.lock):
        profile_before = desktop_config.read_optional_bytes(profile_path)
        metadata_before = desktop_config.read_optional_bytes(paths.metadata)
        state_before = desktop_config.read_optional_bytes(paths.state)
        metadata_after = None
        if metadata_before is not None:
            metadata = desktop_config.validate_metadata(
                desktop_config.parse_object(
                    metadata_before, paths.metadata, "Claude Desktop metadata"
                ),
                paths.metadata,
            )
            metadata_after = desktop_state.revert_metadata(
                metadata,
                prior_applied=desktop_state.previous_selection(state_before, paths.state),
                directory=paths.directory,
            )
        changed = desktop_config.write_configuration(
            [
                (profile_path, profile_before, None, 0o600),
                (
                    paths.metadata,
                    metadata_before,
                    _serialize_json(metadata_after, metadata_before),
                    0o600,
                ),
                (paths.state, state_before, None, 0o600),
                (
                    paths.otel_helper,
                    desktop_config.read_optional_bytes(paths.otel_helper),
                    None,
                    0o700,
                ),
            ]
        )
        return RevertResult(profile_id=PROFILE_ID if changed else None, changed=changed)


def _workspace_selectors(profile: Mapping[str, object]) -> dict[str, object]:
    headers = profile.get("inferenceCustomHeaders")
    if not isinstance(headers, dict):
        return {}
    return {
        name.casefold(): value
        for name, value in headers.items()
        if name.casefold() in {"x-databricks-org-id", "x-databricks-workspace-id"}
    }


def _profile_matches_workspace(profile: dict, workspace: str, headers: dict) -> bool:
    expected_selectors = {name.casefold(): value for name, value in headers.items()}
    return (
        profile.get("inferenceGatewayBaseUrl") == f"{workspace.rstrip('/')}/ai-gateway/anthropic"
        and _workspace_selectors(profile) == expected_selectors
    )


def active_gateway_profile(workspace: str, workspace_id: str | None) -> dict | None:
    paths = _resolve_paths(state_path=None, initialize=False)
    with desktop_config.locked(paths.lock):
        metadata = desktop_config.read_optional_bytes(paths.metadata)
        if (
            metadata is None
            or desktop_config.parse_object(metadata, paths.metadata, "Claude Desktop metadata").get(
                "appliedId"
            )
            != PROFILE_ID
        ):
            return None
        profile_path = paths.directory / f"{PROFILE_ID}.json"
        contents = desktop_config.read_optional_bytes(profile_path)
        if contents is None:
            return None
        profile = desktop_config.parse_object(contents, profile_path, "Claude Desktop profile")
        return (
            profile
            if _profile_matches_workspace(profile, workspace, selector_headers(workspace_id))
            else None
        )


@contextmanager
def desktop_mcp_configuration(workspace: str, mcp_config: dict) -> Iterator[dict | None]:
    """Keep native connector registration consistent with a Cowork plugin update."""
    paths = _resolve_paths(state_path=None, initialize=False)
    profile_path = paths.directory / f"{PROFILE_ID}.json"
    with desktop_config.locked(paths.lock):
        before = desktop_config.read_optional_bytes(profile_path)
        if before is None:
            if mcp_config["mcpServers"]:
                raise ClaudeDesktopUnavailableError(
                    "Configure the Unity Gateway Claude Desktop profile before adding connectors."
                )
            yield None
            return
        profile = desktop_config.parse_object(before, profile_path, "Claude Desktop profile")
        if not _profile_matches_workspace(profile, workspace, workspace_headers(workspace)):
            raise ClaudeDesktopConflictError(
                "Claude Desktop is configured for another workspace. Run ug configure again."
            )
        profile["managedMcpServers"] = desktop_config.render_managed_mcp_servers(mcp_config)
        profile["toolSearchEnabled"] = True
        after = _serialize_json(profile, before)
        desktop_config.write_configuration([(profile_path, before, after, 0o600)])
        try:
            yield profile
        except Exception:
            desktop_config.write_configuration([(profile_path, after, before, 0o600)])
            raise


def _serialize_json(payload: Mapping[str, object] | None, before: bytes | None) -> bytes | None:
    if payload is None:
        return None
    if before is not None:
        try:
            if json.loads(before) == payload:
                return before
        except (UnicodeError, json.JSONDecodeError):
            pass
    return json.dumps(payload, indent=2).encode("utf-8")


def _resolve_paths(*, state_path: Path | str | None, initialize: bool = True) -> _Paths:
    resolved_directory = claude_desktop_directory()
    if resolved_directory is None:
        raise ClaudeDesktopUnsupportedError(
            "Claude Desktop profile configuration is unavailable on this platform."
        )
    if initialize and not resolved_directory.exists():
        if not can_initialize_claude_desktop_directory(resolved_directory):
            raise ClaudeDesktopUnavailableError(
                f"Claude Desktop profile directory is unavailable at {resolved_directory}. "
                "Install/open Claude Desktop once, then run configure again; Unity Gateway will not "
                "install it."
            )
        try:
            resolved_directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ClaudeDesktopUnavailableError(
                f"Could not initialize Claude Desktop profile directory at {resolved_directory}."
            ) from exc
    if resolved_directory.exists() and not resolved_directory.is_dir():
        raise ClaudeDesktopUnavailableError(
            f"Claude Desktop profile path is not a directory: {resolved_directory}."
        )
    resolved_state = Path(state_path) if state_path is not None else APP_DIR / STATE_FILENAME
    return _Paths(
        directory=resolved_directory,
        metadata=resolved_directory / META_FILENAME,
        state=resolved_state,
        lock=resolved_state.with_name(f".{resolved_state.name}.lock"),
        otel_helper=resolved_state.with_name(
            "claude-desktop-otel-headers" + (".cmd" if sys.platform == "win32" else ".sh")
        ),
    )


def can_initialize_claude_desktop_directory(directory: Path) -> bool:
    if sys.platform == "darwin":
        return _claude_desktop_installed()
    if directory.parent.is_dir():
        return True
    return sys.platform == "win32" and _claude_desktop_installed()


_DESKTOP_PACKAGE_PROBE_PHASES = {
    "not-observed": "starting the package probe (no phase observed)",
    "query-packages": "querying the installed Claude packages",
    "query-manifest": "reading the Claude package manifest",
    "check-executable": "checking the Claude executable",
}


def _desktop_package_probe_diagnostics(stderr: str | bytes | None) -> tuple[str, str]:
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    phase = "not-observed"
    errors = []
    for line in (stderr or "").splitlines():
        if line.startswith("UG_DESKTOP_PROBE_PHASE="):
            candidate = line.removeprefix("UG_DESKTOP_PROBE_PHASE=")
            if candidate in _DESKTOP_PACKAGE_PROBE_PHASES:
                phase = candidate
        else:
            errors.append(line)
    return phase, ("\n".join(errors).strip() or "No error details returned")[:500]


def _desktop_package_probe_timeout(stderr: str | bytes | None) -> ClaudeDesktopUnavailableError:
    phase, _ = _desktop_package_probe_diagnostics(stderr)
    return ClaudeDesktopUnavailableError(
        "Checking the installed Claude Desktop package timed out after 30 seconds while "
        f"{_DESKTOP_PACKAGE_PROBE_PHASES[phase]}.\n"
        f"Desktop package probe phase: {phase}\n"
        "Run ug configure again"
    )


def _claude_desktop_installed(*, home: Path | str | None = None) -> bool:
    if sys.platform != "win32":
        home_path = Path(home) if home is not None else Path.home()
        return any(
            path.is_dir()
            for path in (
                Path("/Applications/Claude.app"),
                home_path / "Applications" / "Claude.app",
            )
        )

    powershell = windows_system32_dir() / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    command = r"""
$ErrorActionPreference = 'Stop'
try {
    [Console]::Error.WriteLine('UG_DESKTOP_PROBE_PHASE=query-packages')
    foreach ($package in Get-AppxPackage -Name Claude) {
        [Console]::Error.WriteLine('UG_DESKTOP_PROBE_PHASE=query-manifest')
        $manifest = Get-AppxPackageManifest -Package $package.PackageFullName
        [Console]::Error.WriteLine('UG_DESKTOP_PROBE_PHASE=check-executable')
        foreach ($app in $manifest.Package.Applications.Application) {
            if ($app.Executable -match '(^|[\\/])claude\.exe$' -and
                (Test-Path -LiteralPath (Join-Path $package.InstallLocation $app.Executable) -PathType Leaf)) {
                exit 0
            }
        }
    }
    exit 3
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 2
}
"""
    try:
        result = subprocess_cross_os.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", command],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise _desktop_package_probe_timeout(exc.stderr) from exc
    except OSError as exc:
        raise ClaudeDesktopUnavailableError(
            f"Could not start PowerShell to check the installed Claude Desktop package: {exc}"
        ) from exc
    if result.returncode not in (0, 3):
        _, detail = _desktop_package_probe_diagnostics(result.stderr)
        raise ClaudeDesktopUnavailableError(
            "Could not query the installed Claude Desktop package "
            f"(PowerShell exit code {result.returncode}): {detail}"
        )
    return result.returncode == 0
