"""Pi coding agent: writes a ucode-private models.json with Databricks-backed providers.

Pi (https://pi.dev) is a multi-provider coding agent. We register three
providers in its `models.json`, each speaking the API dialect best suited to
that family's gateway path:

- `databricks-claude`  (api: anthropic-messages)       → /ai-gateway/anthropic
- `databricks-openai`  (api: openai-responses)         → /ai-gateway/codex/v1
- `databricks-gemini`  (api: google-generative-ai)     → /ai-gateway/gemini/v1beta

Per-provider `compat` flags work around fields the gateway translators reject:

- claude: `supportsEagerToolInputStreaming: false` — the Anthropic translator
  rejects `tools[].eager_input_streaming` on the streaming + tools path that
  pi uses for every request. With this flag pi omits the per-tool field and
  sends the legacy `anthropic-beta: fine-grained-tool-streaming-...` header
  instead, which the gateway accepts.

Gateway Claude ids are not in Pi's built-in catalog, so a bare `{"id": ...}`
entry would get Pi's custom-model defaults (a 128K context and 16K output).
Each Claude entry declares `contextWindow` and `maxTokens`: the limits the
gateway's Anthropic listing reports for the model (saved at discovery), else
`claude_token_limits`, the name-based limits Copilot also falls back to. The
listing comes first because a custom service name says nothing about the model
it serves.

OSS / Databricks-foundation models (Llama, Qwen, etc.) are not exposed via
pi today — they live behind /ai-gateway/mlflow/v1 with per-model
`max_tokens` caps that pi has no global way to honor without per-model
config we don't currently maintain.

Each provider's `apiKey` is pi's `!command` config value rather than a baked
bearer, so pi mints one per request via `ug auth-token` and nothing that
expires is written to `models.json` (the on-demand model OpenCode's auth plugin
already uses). A token still reaches the process environment: `launch` exports
`OAUTH_TOKEN` as before.
"""

from __future__ import annotations

import os
import shlex
import signal

from ucode import metrics
from ucode.agents.copilot import claude_token_limits, saved_limits
from ucode.config_io import (
    APP_DIR,
    ToolSpec,
    backup_existing_file,
    deep_merge_dict,
    read_json_safe,
    write_json_file,
)
from ucode.constants import AI_GATEWAY_REQUEST_TAGS_HEADER
from ucode.custom_oauth import state_cli_profile
from ucode.databricks import (
    ANTHROPIC_FAMILIES,
    AnthropicModelCatalog,
    build_auth_token_argv,
    build_pi_base_urls,
    classify_model_family,
    get_databricks_token,
)
from ucode.os_compatibility import subprocess_cross_os
from ucode.smart_routing.routing import unwrap_anthropic_gateway_model
from ucode.state import mark_tool_managed, save_state
from ucode.telemetry import agent_version, ucode_user_agent, ug_version
from ucode.workspace import workspace_headers

from .args import LaunchOptions
from .request_tags import request_tags_header_value

PI_UCODE_HOME = APP_DIR / "pi-home"
PI_CONFIG_DIR = PI_UCODE_HOME / ".pi" / "agent"
PI_CONFIG_PATH = PI_CONFIG_DIR / "models.json"
PI_SETTINGS_PATH = PI_CONFIG_DIR / "settings.json"
PI_BACKUP_PATH = APP_DIR / "pi-models.backup.json"
PI_SETTINGS_BACKUP_PATH = APP_DIR / "pi-settings.backup.json"

SPEC: ToolSpec = {
    "binary": "pi",
    "package": "@earendil-works/pi-coding-agent",
    "display": "Pi",
    "config_path": PI_CONFIG_PATH,
    "backup_path": PI_BACKUP_PATH,
}

PROVIDER_NAMES = (
    "databricks-claude",
    "databricks-openai",
    "databricks-gemini",
)

PROVIDER_KEYS: list[list[str]] = [["providers", name] for name in PROVIDER_NAMES]

# Old provider names earlier ucode versions wrote; cleaned up on each write so
# users don't end up with stale entries pointing at routes that 400.
LEGACY_PROVIDER_NAMES = ("databricks-anthropic", "databricks-codex", "databricks-oss")


# Per-workspace `{model: [max_input_tokens, max_tokens]}` from the gateway's Anthropic listing,
# for every model it reports limits for (Claude and GPT among them). Only Claude entries read it
# today.
MODEL_LIMITS_STATE_KEY = "pi_model_limits"


def model_limits_state(listing: AnthropicModelCatalog) -> dict[str, list[int]]:
    """The listing's limits in the form discovery saves under ``MODEL_LIMITS_STATE_KEY``.

    The listing names some services by gateway alias (``anthropic-aigw-<hash>-<name>``); Pi
    sends the full name, so the limits are keyed by it."""
    return {
        unwrap_anthropic_gateway_model(model): list(limit)
        for model, limit in listing.model_id_to_limits.items()
    }


def _claude_model_entry(model_id: str, listed_limits: dict[str, tuple[int, int]]) -> dict:
    """A databricks-claude model entry with its context window and output limit."""
    context, output = (
        listed_limits.get(model_id) or claude_token_limits(model_id) or (200_000, 32_000)
    )
    return {"id": model_id, "contextWindow": context, "maxTokens": output}


def _resolve_model_selector(
    model: str,
    claude_models: dict[str, str],
    codex_models: list[str],
    gemini_models: list[str],
) -> str:
    """Return a Pi model selector in `<provider>/<model>` form when possible."""
    for name in PROVIDER_NAMES:
        if model.startswith(f"{name}/"):
            return model
    if model in claude_models.values():
        return f"databricks-claude/{model}"
    if model in codex_models:
        return f"databricks-openai/{model}"
    if model in gemini_models:
        return f"databricks-gemini/{model}"
    return model


def render_overlay(
    model: str,
    api_key: str,
    pi_base_urls: dict[str, str],
    claude_models: dict[str, str],
    codex_models: list[str],
    gemini_models: list[str],
    model_limits: dict[str, tuple[int, int]] | None = None,
) -> tuple[dict, list[list[str]]]:
    """Return (overlay, managed_key_paths) for Pi's private agent config.

    ``api_key`` is a pi config value, not necessarily a literal bearer: see
    ``build_pi_api_key`` for the `!command` form every provider gets. ``model_limits``
    holds the gateway-listed ``(max_input_tokens, max_tokens)`` per model."""
    listed_limits = model_limits or {}
    providers: dict = {}
    keys: list[list[str]] = [["model"]]
    # Pi expands header values that match an env var name. Our UA contains
    # `/` and a space so it can never collide — safe to pass as a literal.
    ua_headers = {"User-Agent": ucode_user_agent(ug_version(), f"pi/{agent_version('pi')}")}
    request_tags = request_tags_header_value()
    if request_tags:
        # Similarly to UA, request_tags is a JSON object (validated in `request_tags_header_value()`)
        # so it can never collide with an env var name
        ua_headers[AI_GATEWAY_REQUEST_TAGS_HEADER] = request_tags
    gateway_url = next(iter(pi_base_urls.values()), None)
    if gateway_url:
        ua_headers.update(workspace_headers(gateway_url))

    claude_ids = sorted(set(claude_models.values()))
    if claude_ids:
        providers["databricks-claude"] = {
            "baseUrl": pi_base_urls["claude"],
            "api": "anthropic-messages",
            "apiKey": api_key,
            "authHeader": True,
            # Gateway's Anthropic translator rejects per-tool
            # `eager_input_streaming` on the streaming + tools path. Pi sends
            # the legacy beta header instead when this is false.
            "compat": {"supportsEagerToolInputStreaming": False},
            "headers": ua_headers,
            "models": [_claude_model_entry(m, listed_limits) for m in claude_ids],
        }
        keys.append(["providers", "databricks-claude"])
    if codex_models:
        providers["databricks-openai"] = {
            "baseUrl": pi_base_urls["openai"],
            "api": "openai-responses",
            "apiKey": api_key,
            "authHeader": True,
            "headers": ua_headers,
            "models": [{"id": m} for m in codex_models],
        }
        keys.append(["providers", "databricks-openai"])
    if gemini_models:
        providers["databricks-gemini"] = {
            "baseUrl": pi_base_urls["gemini"],
            "api": "google-generative-ai",
            "apiKey": api_key,
            "authHeader": True,
            "headers": ua_headers,
            "models": [{"id": m} for m in gemini_models],
        }
        keys.append(["providers", "databricks-gemini"])
    overlay: dict = {
        "model": _resolve_model_selector(model, claude_models, codex_models, gemini_models),
    }
    if providers:
        overlay["providers"] = providers
    return overlay, keys


def build_pi_api_key(state: dict) -> str:
    """Return the `!command` apiKey value pi resolves before every request.

    Pi runs a leading-`!` config value as a command and uses its stdout, and it
    resolves the provider apiKey per provider request rather than once per
    process, so the token is minted on demand and never lands in the config.

    No `--force-refresh`: pi has no token cache of its own on this path, so
    forcing a mint would round-trip to the workspace every turn. Plain
    `auth-token` serves the CLI's cached token until it nears expiry.

    Always POSIX-quoted: pi runs `!command` values through bash on every OS
    (Git Bash on Windows), which strips the backslashes from a cmd.exe-style
    ``C:\\...\\ug.exe`` path."""
    argv = build_auth_token_argv(
        state["workspace"],
        state_cli_profile(state),
        use_pat=bool(state.get("use_pat")),
    )
    return "!" + shlex.join(argv)


def write_tool_config(
    state: dict,
    model: str,
    token: str | None = None,
) -> tuple[dict, str]:
    backup_existing_file(PI_CONFIG_PATH, PI_BACKUP_PATH)
    if token is None:
        token = get_databricks_token(state["workspace"], state_cli_profile(state))
    pi_base_urls = state.get("base_urls", {}).get("pi") or build_pi_base_urls(state["workspace"])
    managed_families = _managed_model_families(state)
    claude_models, codex_models, gemini_models = managed_families or (
        state.get("claude_models") or {},
        state.get("codex_models") or [],
        state.get("gemini_models") or [],
    )
    overlay, managed_keys = render_overlay(
        model,
        build_pi_api_key(state),
        pi_base_urls,
        claude_models,
        codex_models,
        gemini_models,
        saved_limits(state.get(MODEL_LIMITS_STATE_KEY)),
    )
    existing = read_json_safe(PI_CONFIG_PATH)
    providers = existing.get("providers")
    if isinstance(providers, dict):
        for stale in (*PROVIDER_NAMES, *LEGACY_PROVIDER_NAMES):
            providers.pop(stale, None)
    merged = deep_merge_dict(existing, overlay)
    write_json_file(PI_CONFIG_PATH, merged)
    _write_settings(overlay["model"])
    state = mark_tool_managed(state, "pi", managed_keys)
    save_state(state)
    return state, token


def _write_settings(model_selector: str) -> None:
    # Pin defaultProvider/defaultModel in settings.json so Pi doesn't fall
    # through to an env-key-backed provider (e.g. HF_TOKEN exposing
    # huggingface) in `findInitialModel` when no --model is passed.
    provider, _, model_id = model_selector.partition("/")
    if not model_id:
        return
    backup_existing_file(PI_SETTINGS_PATH, PI_SETTINGS_BACKUP_PATH)
    existing = read_json_safe(PI_SETTINGS_PATH)
    merged = deep_merge_dict(existing, {"defaultProvider": provider, "defaultModel": model_id})
    write_json_file(PI_SETTINGS_PATH, merged)


def _managed_model_families(state: dict) -> tuple[dict[str, str], list[str], list[str]] | None:
    """Split a managed config's ``pi_models`` into the per-family inputs Pi's providers need.

    Pi builds one provider block per family, so a flat list has to be classified back out. Returns
    None when the managed models yield no family Pi can serve, leaving the workspace-wide discovery
    lists in play rather than writing a config with no usable provider.
    """
    managed = state.get("pi_models")
    if not isinstance(managed, list) or not managed:
        return None
    claude: dict[str, str] = {}
    codex: list[str] = []
    gemini: list[str] = []
    for model in managed:
        if not isinstance(model, str) or not model.strip():
            continue
        family = classify_model_family(model)
        if family in ANTHROPIC_FAMILIES:
            claude.setdefault(family, model)
        elif family == "codex":
            codex.append(model)
        elif family == "gemini":
            gemini.append(model)
    if not (claude or codex or gemini):
        return None
    return claude, codex, gemini


def default_model(state: dict) -> str | None:
    """Prefer Claude opus → sonnet → haiku; fall back to codex, gemini.

    A managed config's ``pi_default_model`` and ``pi_models`` both win outright: the former is
    the admin's chosen session start, the latter their allowlist. Workspace-wide discovery falls back.
    """
    if isinstance(state.get("pi_default_model"), str):
        return state.get("pi_default_model")
    managed = state.get("pi_models")
    if isinstance(managed, list) and managed:
        return managed[0]
    claude_models = state.get("claude_models") or {}
    for family in ("opus", "sonnet", "haiku"):
        if claude_models.get(family):
            return claude_models[family]
    codex_models = state.get("codex_models") or []
    if codex_models:
        return codex_models[0]
    gemini_models = state.get("gemini_models") or []
    return gemini_models[0] if gemini_models else next(iter(claude_models.values()), None)


def _configure_launch(state: dict) -> str:
    model = default_model(state)
    if not model:
        raise RuntimeError("No Pi model is available on this workspace.")
    _, token = write_tool_config(state, model)
    return token


def build_runtime_env(token: str) -> dict[str, str]:
    env = os.environ.copy()
    env["OAUTH_TOKEN"] = token
    env["PI_CODING_AGENT_DIR"] = str(PI_CONFIG_DIR)
    return env


def launch(state: dict, tool_args: list[str], *, options: LaunchOptions) -> None:
    """Launch Pi; it re-resolves its apiKey command per request, so no refresher."""
    token = _configure_launch(state)
    env = build_runtime_env(token)

    metrics.agent_handoff()
    proc = subprocess_cross_os.popen([SPEC["binary"], *tool_args], env=env)
    try:
        returncode = proc.wait()
    except KeyboardInterrupt:
        proc.send_signal(signal.SIGINT)
        returncode = proc.wait()

    raise SystemExit(returncode)


def validate_cmd(binary: str) -> list[str]:
    return [binary, "--print", "say hi in 5 words or less"]
