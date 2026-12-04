"""Oh My Pi (`omp`) coding agent: writes isolated models.yml and config.yml."""

from __future__ import annotations

import copy
import os
import shlex
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path

import yaml

from ucode.config_io import (
    APP_DIR,
    ToolSpec,
    apply_json_mcp_diff,
    backup_existing_file,
    deep_merge_dict,
    read_json_safe,
    write_yaml_file,
)
from ucode.constants import AI_GATEWAY_REQUEST_TAGS_HEADER
from ucode.databricks import (
    ModelMetadata,
    _network_error_reason,
    build_auth_token_argv,
    build_omp_base_urls,
    fetch_model_metadata,
    get_databricks_token,
    model_token_limits,
)
from ucode.launcher import exec_or_spawn
from ucode.os_compatibility import subprocess_cross_os, system_cross_os
from ucode.state import mark_tool_managed, save_state
from ucode.telemetry import agent_version, ucode_user_agent, ug_version
from ucode.ui import print_warning
from ucode.workspace import workspace_headers

from .args import LaunchOptions, explicit_model_arg_value, has_explicit_model_arg
from .request_tags import request_tags_header_value

OMP_BINARY = "omp"
OMP_UCODE_HOME = APP_DIR / "omp-home"
OMP_AGENT_DIR = OMP_UCODE_HOME / ".omp" / "agent"
OMP_MODELS_PATH = OMP_AGENT_DIR / "models.yml"
OMP_CONFIG_PATH = OMP_AGENT_DIR / "config.yml"
OMP_MCP_PATH = OMP_AGENT_DIR / "mcp.json"
OMP_MODELS_BACKUP_PATH = APP_DIR / "omp-models.backup.yml"
OMP_CONFIG_BACKUP_PATH = APP_DIR / "omp-config.backup.yml"

OMP_INSTALL_SCRIPT_URL = "https://omp.sh/install"
OMP_WINDOWS_INSTALL_SCRIPT_URL = "https://omp.sh/install.ps1"

SPEC: ToolSpec = {
    "binary": OMP_BINARY,
    "package": "@oh-my-pi/pi-coding-agent",
    "display": "Oh My Pi",
    "config_path": OMP_MODELS_PATH,
    "backup_path": OMP_MODELS_BACKUP_PATH,
}

INSTALL_HINT = (
    f"Install it with `curl -fsSL {OMP_INSTALL_SCRIPT_URL} | sh` (macOS/Linux) "
    f"or `irm {OMP_WINDOWS_INSTALL_SCRIPT_URL} | iex` (Windows)"
)

PROVIDER_NAMES = (
    "databricks-claude",
    "databricks-openai",
    "databricks-gemini",
    "databricks-oss",
)

PROVIDER_KEYS: list[list[str]] = [["providers", name] for name in PROVIDER_NAMES]

LEGACY_PROVIDER_NAMES = ("databricks-anthropic", "databricks-codex")


def resolve_binary() -> str | None:
    """Locate ``omp`` on PATH or in its standard standalone/Bun install directories."""
    found = shutil.which(OMP_BINARY)
    if found:
        return found

    pi_install_dir = os.environ.get("PI_INSTALL_DIR", "").strip()
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        candidates = [
            *([Path(pi_install_dir) / f"{OMP_BINARY}.exe"] if pi_install_dir else []),
            Path(local_app_data) / "omp" / f"{OMP_BINARY}.exe",
            Path.home() / ".bun" / "bin" / f"{OMP_BINARY}.exe",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
        return None

    candidates = [
        *([Path(pi_install_dir) / OMP_BINARY] if pi_install_dir else []),
        Path.home() / ".local" / "bin" / OMP_BINARY,
        Path.home() / ".bun" / "bin" / OMP_BINARY,
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def install_binary() -> None:
    """Install Oh My Pi using the official standalone installer (with Bun fallback on POSIX)."""
    if sys.platform == "win32":
        pwsh = shutil.which("pwsh") or shutil.which("powershell")
        if pwsh is None:
            candidate = (
                system_cross_os.windows_system32_dir()
                / "WindowsPowerShell"
                / "v1.0"
                / "powershell.exe"
            )
            if candidate.is_file():
                pwsh = str(candidate)
        if pwsh is None:
            raise RuntimeError(f"PowerShell is required to install Oh My Pi. {INSTALL_HINT}.")
        try:
            with urllib.request.urlopen(OMP_WINDOWS_INSTALL_SCRIPT_URL, timeout=60) as response:
                script = response.read()
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError(
                f"Could not download the Oh My Pi installer ({_network_error_reason(exc)})"
            ) from exc
        with tempfile.TemporaryDirectory(prefix="ug-omp-install-") as tmp:
            script_path = Path(tmp) / "install.ps1"
            script_path.write_bytes(script)
            subprocess_cross_os.run(
                [pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path)],
                check=True,
                timeout=300,
            )
        return

    sh = shutil.which("sh") or shutil.which("bash")
    if sh is None:
        raise RuntimeError(f"`sh` is required to install Oh My Pi. {INSTALL_HINT}.")
    if shutil.which("curl") is None:
        if shutil.which("bun") is not None:
            subprocess_cross_os.run(
                ["bun", "install", "-g", SPEC["package"]],
                check=True,
                timeout=300,
            )
            return
        raise RuntimeError(f"`curl` is required to install Oh My Pi. {INSTALL_HINT}.")

    try:
        with urllib.request.urlopen(OMP_INSTALL_SCRIPT_URL, timeout=60) as response:
            script = response.read()
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(
            f"Could not download the Oh My Pi installer ({_network_error_reason(exc)})"
        ) from exc
    with tempfile.TemporaryDirectory(prefix="ug-omp-install-") as tmp:
        script_path = Path(tmp) / "install.sh"
        script_path.write_bytes(script)
        subprocess_cross_os.run([sh, str(script_path)], check=True, timeout=300)


def _version() -> str:
    return agent_version(resolve_binary() or SPEC["binary"])


def configured_paths(state: dict) -> list[str]:
    return [str(OMP_MODELS_PATH), str(OMP_CONFIG_PATH)]


def _resolve_model_selector(
    model: str,
    claude_models: dict[str, str],
    codex_models: list[str],
    gemini_models: list[str],
    oss_models: Sequence[str] = (),
) -> str:
    """Return an Oh My Pi model selector in ``<provider>/<model>`` form when possible."""
    if model.startswith(tuple(f"{name}/" for name in PROVIDER_NAMES)) or "/" in model:
        return model
    base, sep, suffix = model.partition(":")
    if base in claude_models.values():
        return f"databricks-claude/{base}{sep}{suffix}"
    if base in codex_models:
        return f"databricks-openai/{base}{sep}{suffix}"
    if base in gemini_models:
        return f"databricks-gemini/{base}{sep}{suffix}"
    if base in oss_models:
        return f"databricks-oss/{base}{sep}{suffix}"
    return model


def resolve_explicit_model(model: str, state: dict) -> str:
    """Resolve and validate a model explicitly selected for an Oh My Pi launch."""
    selector = model.strip()
    if not selector:
        raise RuntimeError("Oh My Pi model must not be empty.")

    claude_models = state.get("claude_models") or {}
    codex_models = state.get("codex_models") or []
    gemini_models = state.get("gemini_models") or []
    oss_models = state.get("oss_models") or []

    if "/" not in selector:
        base, sep, suffix = selector.partition(":")
        resolved = _resolve_model_selector(
            base, claude_models, codex_models, gemini_models, oss_models
        )
        if resolved != base:
            return f"{resolved}{sep}{suffix}"
        raise RuntimeError(
            f"Oh My Pi model '{selector}' is not configured. "
            "Choose a discovered model id or pass a provider/model selector."
        )

    provider, _, model_id = selector.partition("/")
    if not provider or not model_id:
        raise RuntimeError("Oh My Pi model selector must use provider/model form.")
    if provider not in PROVIDER_NAMES:
        return selector

    base_id = model_id.partition(":")[0]
    bucket_match = (
        (provider == "databricks-claude" and base_id in claude_models.values())
        or (provider == "databricks-openai" and base_id in codex_models)
        or (provider == "databricks-gemini" and base_id in gemini_models)
        or (provider == "databricks-oss" and base_id in oss_models)
    )
    if bucket_match:
        return selector
    raise RuntimeError(
        f"Oh My Pi model '{selector}' is not configured for managed provider '{provider}'."
    )


def _render_model_entry(
    model_id: str,
    model_metadata: Mapping[str, ModelMetadata] | None,
    *,
    apply_token_limits: bool = False,
) -> dict[str, object]:
    meta = model_metadata.get(model_id) if model_metadata else None
    entry: dict[str, object] = (
        {"id": model_id, **copy.deepcopy(dict(meta))} if meta else {"id": model_id}
    )
    if apply_token_limits:
        limits = model_token_limits(model_id)
        if limits is not None:
            entry.setdefault("contextWindow", limits["context"])
            existing_max = entry.get("maxTokens")
            entry["maxTokens"] = (
                min(existing_max, limits["output"])
                if isinstance(existing_max, int)
                else limits["output"]
            )
    return entry


def render_overlay(
    api_key: str,
    omp_base_urls: dict[str, str],
    claude_models: dict[str, str],
    codex_models: list[str],
    gemini_models: list[str],
    oss_models: Sequence[str] = (),
    *,
    model_metadata: Mapping[str, ModelMetadata] | None = None,
) -> tuple[dict, list[list[str]]]:
    """Return ``(overlay, managed_key_paths)`` for Oh My Pi's private ``models.yml``."""
    ua_headers: dict[str, str] = {
        "User-Agent": ucode_user_agent(ug_version(), f"omp/{_version()}"),
    }
    request_tags = request_tags_header_value()
    if request_tags:
        ua_headers[AI_GATEWAY_REQUEST_TAGS_HEADER] = request_tags
    gateway_url = next(iter(omp_base_urls.values()), None)
    if gateway_url:
        ua_headers.update(workspace_headers(gateway_url))

    providers: dict = {}
    keys: list[list[str]] = []

    claude_ids = sorted(set(claude_models.values()))
    if claude_ids:
        providers["databricks-claude"] = {
            "baseUrl": omp_base_urls["claude"],
            "api": "anthropic-messages",
            # Explicit API-key auth disables omp's Claude-Code OAuth shaping so
            # User-Agent, tool names, and system prompts reach the gateway intact.
            "auth": "apiKey",
            "apiKey": api_key,
            "authHeader": True,
            "disableStrictTools": True,
            "compat": {
                "supportsEagerToolInputStreaming": False,
                # Newer Claude models reject `temperature` (e.g. omp's background
                # skill-description optimization sends `temperature: 0`).
                "supportsSamplingParams": False,
            },
            "headers": dict(ua_headers),
            "models": [_render_model_entry(m, model_metadata) for m in claude_ids],
        }
        keys.append(["providers", "databricks-claude"])
    if codex_models:
        providers["databricks-openai"] = {
            "baseUrl": omp_base_urls["openai"],
            "api": "openai-responses",
            "apiKey": api_key,
            "authHeader": True,
            "headers": dict(ua_headers),
            "models": [_render_model_entry(m, model_metadata) for m in codex_models],
        }
        keys.append(["providers", "databricks-openai"])
    if gemini_models:
        providers["databricks-gemini"] = {
            "baseUrl": omp_base_urls["gemini"],
            "api": "google-generative-ai",
            "apiKey": api_key,
            "authHeader": True,
            "headers": dict(ua_headers),
            "models": [_render_model_entry(m, model_metadata) for m in gemini_models],
        }
        keys.append(["providers", "databricks-gemini"])
    if oss_models and omp_base_urls.get("oss"):
        providers["databricks-oss"] = {
            "baseUrl": omp_base_urls["oss"],
            "api": "openai-completions",
            "apiKey": api_key,
            "authHeader": True,
            "disableStrictTools": True,
            "compat": {
                "supportsStore": False,
                "supportsStrictMode": False,
                "supportsDeveloperRole": False,
                "maxTokensField": "max_tokens",
            },
            "headers": dict(ua_headers),
            "models": [
                _render_model_entry(m, model_metadata, apply_token_limits=True) for m in oss_models
            ],
        }
        keys.append(["providers", "databricks-oss"])

    overlay: dict = {"providers": providers} if providers else {}
    return overlay, keys


def build_omp_api_key(state: dict) -> str:
    """Return the POSIX-quoted ``!command`` apiKey value resolved per request by ``omp``."""
    argv = build_auth_token_argv(
        state["workspace"],
        state.get("profile"),
        use_pat=bool(state.get("use_pat")),
    )
    return "!" + shlex.join(argv)


def _read_yaml_for_merge(path: Path) -> dict | None:
    """Read an existing YAML mapping for merge, or return ``None`` if corrupt/non-mapping."""
    try:
        if not path.exists():
            return {}
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return None
    if data is None:
        return {}
    return data if isinstance(data, dict) else None


def _write_default_model(model_selector: str, *, preserve_existing: bool = False) -> None:
    provider, _, model_id = model_selector.partition("/")
    if not provider or not model_id:
        return
    existing = _read_yaml_for_merge(OMP_CONFIG_PATH)
    if existing is None:
        print_warning(
            f"Skipping {OMP_CONFIG_PATH}: existing YAML could not be parsed as a mapping."
        )
        return
    if preserve_existing:
        roles = existing.get("modelRoles")
        if (
            isinstance(roles, dict)
            and isinstance(roles.get("default"), str)
            and roles["default"].strip()
        ):
            return
    backup_existing_file(OMP_CONFIG_PATH, OMP_CONFIG_BACKUP_PATH)
    merged = deep_merge_dict(existing, {"modelRoles": {"default": model_selector}})
    write_yaml_file(OMP_CONFIG_PATH, merged)


def write_tool_config(
    state: dict,
    model: str,
    token: str | None = None,
    *,
    preserve_existing_default: bool = False,
    refresh_metadata: bool = True,
) -> tuple[dict, str]:
    backup_existing_file(OMP_MODELS_PATH, OMP_MODELS_BACKUP_PATH)
    if token is None:
        token = get_databricks_token(state["workspace"], state.get("profile"))
    omp_base_urls = {
        **build_omp_base_urls(state["workspace"]),
        **(state.get("base_urls", {}).get("omp") or {}),
    }
    claude_models = state.get("claude_models") or {}
    codex_models = state.get("codex_models") or []
    gemini_models = state.get("gemini_models") or []
    oss_models = state.get("oss_models") or []

    model_metadata = state.get("omp_model_metadata") or {}
    if (refresh_metadata or not model_metadata) and (
        fetched := fetch_model_metadata(
            state["workspace"],
            token,
            [*claude_models.values(), *codex_models, *gemini_models, *oss_models],
        )
    ):
        model_metadata = state["omp_model_metadata"] = fetched
    overlay, managed_keys = render_overlay(
        build_omp_api_key(state),
        omp_base_urls,
        claude_models,
        codex_models,
        gemini_models,
        oss_models,
        model_metadata=model_metadata or None,
    )
    existing = _read_yaml_for_merge(OMP_MODELS_PATH)
    if existing is None:
        print_warning(
            f"Skipping {OMP_MODELS_PATH}: existing YAML could not be parsed as a mapping."
        )
    else:
        providers = existing.get("providers")
        if isinstance(providers, dict):
            for stale in (*PROVIDER_NAMES, *LEGACY_PROVIDER_NAMES):
                providers.pop(stale, None)
        elif "providers" in existing:
            existing["providers"] = {}
        merged = deep_merge_dict(existing, overlay)
        write_yaml_file(OMP_MODELS_PATH, merged)

    model_selector = _resolve_model_selector(
        model, claude_models, codex_models, gemini_models, oss_models
    )
    _write_default_model(model_selector, preserve_existing=preserve_existing_default)
    state = mark_tool_managed(state, "omp", managed_keys)
    save_state(state)
    return state, token


def default_model(state: dict) -> str | None:
    """Prefer Claude opus → sonnet → haiku; fall back to codex, gemini, oss."""
    claude_models = state.get("claude_models") or {}
    for family in ("opus", "sonnet", "haiku"):
        if claude_models.get(family):
            return claude_models[family]
    codex_models = state.get("codex_models") or []
    if codex_models:
        return codex_models[0]
    gemini_models = state.get("gemini_models") or []
    if gemini_models:
        return gemini_models[0]
    if claude_models:
        return next(iter(claude_models.values()))
    oss_models = state.get("oss_models") or []
    return oss_models[0] if oss_models else None


def _configure_launch(state: dict) -> str:
    selected = default_model(state)
    if not selected:
        raise RuntimeError("No Oh My Pi model is available on this workspace.")
    _, token = write_tool_config(
        state, selected, preserve_existing_default=True, refresh_metadata=False
    )
    return token


def build_runtime_env() -> dict[str, str]:
    """Return the child environment pointing Oh My Pi at ug's isolated agent directory.

    ``omp`` ignores ``PI_CODING_AGENT_DIR`` when ``OMP_PROFILE`` / ``PI_PROFILE`` or
    ``PI_CONFIG_DIR`` is set, so inherited overrides are cleared while ``HOME`` stays intact
    for ``~/.agents/skills``, git, and SSH. ``OMP_SKIP_SETUP`` defaults to ``"1"`` so
    first-run TTY launches skip the interactive provider sign-in wizard (``models.yml``
    already configures Databricks Gateway auth).
    """
    env = os.environ.copy()
    for key in ("OMP_PROFILE", "PI_PROFILE", "PI_CONFIG_DIR"):
        env.pop(key, None)
    env["PI_CODING_AGENT_DIR"] = str(OMP_AGENT_DIR)
    env.setdefault("OMP_SKIP_SETUP", "1")
    return env


def launch(state: dict, tool_args: list[str], *, options: LaunchOptions) -> None:
    """Launch Oh My Pi with the selected model and isolated agent configuration."""
    raw_model = explicit_model_arg_value(tool_args)
    model = raw_model if raw_model is not None else options.user_pinned_model
    if model is not None:
        model = resolve_explicit_model(model, state)
    if not options.already_configured:
        _configure_launch(state)
    env = build_runtime_env()

    if model is not None and not has_explicit_model_arg(tool_args):
        try:
            separator = tool_args.index("--")
        except ValueError:
            separator = len(tool_args)
        tool_args = [
            *tool_args[:separator],
            "--model",
            model,
            *tool_args[separator:],
        ]

    binary = resolve_binary() or SPEC["binary"]
    exec_or_spawn([binary, *tool_args], env=env)


def validate_cmd(binary: str) -> list[str]:
    return [binary, "--print", "--no-session", "say hi in 5 words or less"]


def build_mcp_server_entry(argv: list[str]) -> dict:
    """Return a stdio ``mcpServers`` entry matching Oh My Pi's ``mcp-schema.json``."""
    return {"command": argv[0], "args": list(argv[1:])}


def write_user_mcp_servers(add: dict[str, dict], remove: set[str]) -> set[str]:
    """Apply ``add``/``remove`` to Oh My Pi's ``mcpServers`` in a single read-modify-write."""
    return apply_json_mcp_diff(OMP_MCP_PATH, "mcpServers", add, remove)


def write_mcp_server_config(name: str, argv: list[str]) -> bool:
    """Register one stdio MCP server; True when an entry of that name was replaced."""
    servers = read_json_safe(OMP_MCP_PATH).get("mcpServers")
    replaced = isinstance(servers, dict) and name in servers
    write_user_mcp_servers({name: build_mcp_server_entry(argv)}, set())
    return replaced


def remove_mcp_server_config(name: str) -> bool:
    """Remove one stdio MCP server without creating ``mcp.json`` when absent."""
    servers = read_json_safe(OMP_MCP_PATH).get("mcpServers")
    if not isinstance(servers, dict) or name not in servers:
        return False
    return bool(write_user_mcp_servers({}, {name}))
