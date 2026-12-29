"""Resolve the effective agent settings from the managed config plus local ucode state.

The managed config (``/etc/unitygateway/managed-settings.json``, published through the Unity Gateway
and refreshed from the workspace at launch through :mod:`ucode.managed_config`) and the developer's own
ucode state (``~/.ucode/state.json``) stay separate files — they are never merged on disk. Instead
this module resolves them *per key* at config-write time: whatever the manifest specifies wins, and
anything it leaves unset falls back to
the developer's ucode state. The resolved view is what gets rendered into the agent config files
(e.g. ``~/.claude/ucode-settings.json``), so managed settings take precedence for every ``ucode``
command without either file being rewritten.

Only settings the developer set *through* ucode participate in the fallback. Settings they wrote by
hand outside ucode (``~/.claude/settings.json``, etc.) are not read here — Claude Code merges
those scopes itself at launch, underneath the file ucode passes via ``--settings``.

Everything here is pure: no I/O, no mutation of the inputs. Fetching and persisting the manifest,
and handing the resolved state to the agent config writers, live in :mod:`ucode.managed_config`.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import cast

from ucode.agents import opencode_family
from ucode.agents.model_sources import (
    SCHEMA_MODEL_CATALOGS,
    is_model_source_wildcard,
    resolve_model_sources,
)
from ucode.agents.provider_models import PROVIDER_MODELS_TOOLS, provider_model_ids
from ucode.databricks import ANTHROPIC_FAMILIES, classify_model_family
from ucode.state import MANAGED_OVERLAY_KEY

# Proto model-config slot -> the family key `claude.py`'s render_overlay reads. The manifest keeps
# the proto spelling (`default_opus_model`), while ucode state and render_overlay both key claude
# models by bare family (`opus`), so the two have to be bridged before the settings file is written.
_CLAUDE_FAMILY_SLOTS = {
    "default_opus_model": "opus",
    "default_sonnet_model": "sonnet",
    "default_haiku_model": "haiku",
    "default_fable_model": "fable",
}

# Agents whose workspace model list is bucketed by provider (see `bucket_by_provider`).
PROVIDER_BUCKET_TOOLS = ("opencode", "kilo")

# The provider bucket each `bucket_by_provider` key lands in, and the Kilo/OpenCode provider id
# ug writes for it.
_BUCKET_PROVIDER_IDS = {
    "anthropic": "databricks-anthropic",
    "gemini": "databricks-google",
    "oss": "databricks-oss",
    "openai": "databricks-openai",
    "grok": "databricks-grok",
}

# Agents whose writers support the per-agent managed OTLP tracing flag.
OTEL_TRACING_TOOLS = ("claude", "codex", "copilot")


def _as_dict(value: object) -> dict[str, object]:
    """Return ``value`` as a ``dict[str, object]`` when it is a dict, else an empty dict."""
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _str(value: object) -> str | None:
    """Return a non-empty stripped string, or None."""
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _agent_entry(managed: dict, tool: str) -> dict[str, object]:
    """Return the manifest's config for ``tool``, or an empty dict when it isn't enabled."""
    enabled = _as_dict(_as_dict(managed).get("enabled_agents"))
    return _as_dict(enabled.get(tool))


def _agent_model_config(managed: dict, tool: str) -> dict[str, object]:
    """Return the manifest's normalized ``model_config`` for ``tool``, if any."""
    return _as_dict(_agent_entry(managed, tool).get("model_config"))


def _agent_http_headers(managed: dict, tool: str) -> dict[str, str]:
    """Return the manifest's custom ``http_headers`` for ``tool`` (str->str only)."""
    headers = _as_dict(_agent_entry(managed, tool).get("http_headers"))
    return {k: v for k, v in headers.items() if isinstance(k, str) and isinstance(v, str)}


def managed_otel_tracing_enabled(managed: dict, tool: str) -> bool:
    """Whether managed config enables OTLP trace export for ``tool``."""
    return _agent_entry(managed, tool).get("otel_tracing_enabled") is True


def managed_smart_routing_enabled(managed: dict | None, tool: str) -> bool:
    return _agent_entry(managed or {}, tool).get("smart_routing_enabled") is True


def native_config_section(entry: dict, variant: str, field: str) -> dict | None:
    native = _as_dict(entry.get(variant))
    value = native.get(field)
    return value if isinstance(value, dict) else None


def claude_native_settings(entry: dict) -> dict | None:
    """Use ``agent_native_config.claude_code.managed_settings`` when set, else ``agent_native_settings``."""
    current = native_config_section(entry, "claude_code", "managed_settings")
    if current is not None:
        return current
    legacy = entry.get("agent_native_settings")
    return legacy if isinstance(legacy, dict) else None


def claude_legacy_settings_ignored(entry: dict) -> bool:
    """True when ``agent_native_config.claude_code.managed_settings`` supersedes non-empty legacy ``agent_native_settings``."""
    current = native_config_section(entry, "claude_code", "managed_settings")
    legacy = entry.get("agent_native_settings")
    return current is not None and isinstance(legacy, dict) and bool(legacy)


def managed_state_overrides(managed: dict, tool: str) -> dict[str, object]:
    """The state keys to layer over local state so ``tool``'s writer sees managed settings.

    Each agent reads models from a different shape, so the manifest's list has to be translated.
    Supported tracing flags, Copilot's VS Code switch and harness-native settings are also mapped
    to the state key each writer consumes.
    """
    overrides: dict[str, object] = {}
    models = _manifest_models(managed, tool)
    if models:
        if tool == "claude":
            overrides["claude_models"] = models
        elif tool in ("opencode", "kilo") and isinstance(models, list):
            # OpenCode and Kilo select `provider/model`, so their state is bucketed by provider
            # rather than flat; Kilo reads OpenCode's `opencode_models` view. No override when
            # nothing buckets: an empty dict would replace the developer's own models, leaving the
            # agent with none at all. The machine-wide allow-list still denies those models
            # (see `opencode_family_provider_allow_lists`).
            buckets = bucket_by_provider(models)
            if buckets:
                overrides["opencode_models"] = buckets
        else:
            overrides[f"{tool}_models"] = models
    limits_provider = tool in PROVIDER_MODELS_TOOLS and managed_provider_service(managed, tool)
    if tool in SCHEMA_MODEL_CATALOGS or limits_provider:
        static_models = managed_static_models(managed, tool)
        if limits_provider:
            # The legacy `models` list limits a provider service's models too.
            static_models = static_models or _manifest_models(managed, tool)
        if static_models:
            overrides[f"{tool}_static_models"] = static_models
    default_model = _str(_agent_model_config(managed, tool).get("default_model"))
    if default_model:
        overrides[f"{tool}_default_model"] = default_model
    http_headers = _agent_http_headers(managed, tool)
    if http_headers:
        overrides[f"{tool}_http_headers"] = http_headers
    if tool in OTEL_TRACING_TOOLS and managed_otel_tracing_enabled(managed, tool):
        overrides[f"{tool}_otel_tracing"] = True
    if tool == "copilot" and _agent_entry(managed, tool).get("vscode_integration_enabled") is False:
        overrides["copilot_vscode_integration"] = False
    if tool == "claude":
        claude_entry = _agent_entry(managed, tool)
        if settings := claude_native_settings(claude_entry):
            overrides["claude_settings_passthrough"] = settings
        if claude_legacy_settings_ignored(claude_entry):
            overrides["claude_legacy_native_settings_ignored"] = True
    if tool == "codex" and (
        isinstance(_agent_entry(managed, tool).get("codex"), dict)
        or managed_smart_routing_enabled(managed, tool)
    ):
        overrides["codex_native_config_manifest"] = managed
    if tool in PROVIDER_BUCKET_TOOLS and (
        isinstance(_agent_entry(managed, tool).get(tool), dict)
        or opencode_family_provider_allow_lists(managed, tool)
    ):
        # Written to the agent's machine-wide file, so the admin's keys and the model allow-lists
        # ride along with the manifest.
        overrides[f"{tool}_native_config_manifest"] = managed
    return overrides


def opencode_family_provider_allow_lists(managed: dict, tool: str) -> dict[str, list[str]] | None:
    """Each Databricks provider's model allow-list for Kilo or OpenCode, or None when no list is set.

    The machine-wide config file carries these as `provider.<id>.whitelist`, so only the admin's
    models are usable through any Databricks provider, whatever a developer adds to their own
    config. Every provider gets an entry once there is a list, even an empty one: an empty whitelist
    hides that provider's models, which is what an admin who selected none for it means. A non-empty
    list that buckets into nothing (say, only gpt-oss, which no provider serves) yields all-empty
    whitelists rather than no filter, so the list fails closed: no Databricks model stays usable.
    Under a Model Provider Service the providers a provider launch doesn't use get empty lists, and
    when the admin allows the whole service, the ones it uses get none.
    """
    if tool not in PROVIDER_BUCKET_TOOLS:
        return None
    models = _manifest_models(managed, tool)
    if not isinstance(models, list):
        return None
    if service := managed_provider_service(managed, tool):
        serving = {
            _BUCKET_PROVIDER_IDS[bucket]
            for bucket in opencode_family.PROVIDER_SERVICE_API_BUCKETS.values()
        }
        # No provider launch uses the other providers, so they stay closed.
        closed = {pid: [] for pid in _BUCKET_PROVIDER_IDS.values() if pid not in serving}
        ids = provider_model_ids(models, service)
        if "*" in ids:
            # The admin allowed every model of the service, and a list of ids can't say that: any
            # list would hide models added later, or every model when the listing failed. So the
            # providers that serve the service get none, and the launch checks each model against
            # the service instead.
            return closed
        # A provider's ids don't always tell which of these providers ug puts them under, so each
        # gets the whole list.
        return {**closed, **dict.fromkeys(sorted(serving), ids)}
    buckets = bucket_by_provider(models)
    return {
        provider_id: buckets.get(bucket, []) for bucket, provider_id in _BUCKET_PROVIDER_IDS.items()
    }


def kilo_provider_allow_lists(managed: dict) -> dict[str, list[str]] | None:
    """Each Databricks provider's model allow-list for Kilo, or None when the config sets no list."""
    return opencode_family_provider_allow_lists(managed, "kilo")


def opencode_provider_allow_lists(managed: dict) -> dict[str, list[str]] | None:
    """Each Databricks provider's model allow-list for OpenCode, or None when the config sets no list."""
    return opencode_family_provider_allow_lists(managed, "opencode")


def managed_unservable_models(managed: dict, tool: str, *, state: dict | None = None) -> list[str]:
    """The models the manifest names for ``tool`` when it has no provider to serve any of them.

    Only non-empty when *every* named model is unservable, which is when the translation yields
    nothing, so the caller can say why the admin's list had no effect. opencode and kilo leave out
    gpt-oss and pi takes only the families ug recognizes, so each can be handed a valid model FQN it
    cannot route, and copilot leaves some models out unless discovery, saved in ``state``, found
    them usable. For Kilo and OpenCode the developer's own Databricks
    models are then denied by the machine-wide allow-list when installed, not left usable.
    """
    if tool == "copilot":
        from ucode.agents.copilot import build_copilot_catalog, discovered_models

        listed = managed_static_models(managed, tool) or []
        discovered = discovered_models(state or {})
        usable = build_copilot_catalog(listed, listed=discovered, anthropic_route=discovered)
        return [] if usable else listed
    if tool not in ("opencode", "kilo", "pi") or managed_provider_service(managed, tool):
        # A provider service's models are checked against the service when the agent starts.
        return []
    models = _manifest_models(managed, tool)
    if not isinstance(models, list):
        return []
    servable = (
        bucket_by_provider(models)
        if tool in ("opencode", "kilo")
        else [
            m
            for m in models
            if classify_model_family(m) in (*ANTHROPIC_FAMILIES, "codex", "gemini", "oss")
        ]
    )
    return [] if servable else models


def _manifest_models(managed: dict, tool: str) -> dict | list | None:
    """The manifest's models for ``tool`` in its own vocabulary, or None when it names none."""
    model_config = _agent_model_config(managed, tool)
    if tool == "claude":
        family_slots = _as_dict(model_config.get("default_models_by_model_family"))
        slots: dict[str, str] = {}
        for slot, family in _CLAUDE_FAMILY_SLOTS.items():
            model = _str(family_slots.get(slot))
            if model:
                slots[family] = model
        return slots or None
    if tool in PROVIDER_BUCKET_TOOLS:
        # The admin's static list (`sources`/`model_services`) is the current shape; the legacy
        # `models` key is still read for configs published before it.
        listed = static_model_list(model_config)
        if listed:
            return listed
    manifest_models = model_config.get("models")
    if isinstance(manifest_models, list):
        listed = [model for model in (_str(item) for item in manifest_models) if model]
        return listed or None
    return None


def bucket_by_provider(models: list[str]) -> dict[str, list[str]]:
    """Group model FQNs into OpenCode's provider buckets, mirroring how discovery builds them.

    Discovery derives these from the per-family lists (claude -> anthropic, gemini/oss as-is, and
    codex -> openai through `opencode_family.openai_models`), so the same family classification
    recovers them from a flat manifest list. `openai` then `grok` go last, as in discovery. Models whose
    family can't be identified are dropped.
    """
    buckets: dict[str, list[str]] = {}
    codex: list[str] = []
    grok: list[str] = []
    for model in models:
        family = classify_model_family(model)
        if family in ANTHROPIC_FAMILIES:
            buckets.setdefault("anthropic", []).append(model)
        elif family in ("gemini", "oss"):
            buckets.setdefault(family, []).append(model)
        elif family == "codex":
            codex.append(model)
        elif opencode_family.is_grok_model(model):
            grok.append(model)
    if extra_oss := opencode_family.extra_oss_models(models):
        # After the others, as in discovery, so an admin's existing default doesn't change.
        buckets.setdefault("oss", []).extend(extra_oss)
    if openai := opencode_family.openai_models(codex):
        buckets["openai"] = openai
    if grok:
        buckets["grok"] = grok
    if opencode_family.oss_goes_last(buckets.get("oss", [])):
        buckets["oss"] = buckets.pop("oss")
    return buckets


def managed_enabled_tools(managed: dict) -> list[str]:
    """The tools the managed config enables, in the config's own order.

    Every entry is an agent ucode recognizes: ``normalize_managed_config`` drops enum values this
    build doesn't know, so an unrecognized agent never reaches here."""
    return list(_as_dict(_as_dict(managed).get("enabled_agents")))


def reject_disabled_agent(managed: dict | None, tool: str) -> None:
    """Refuse to launch ``tool`` when the managed config enables other agents but not this one.

    A soft default, not a restriction: the developer can opt out per agent with ``ug agents add``
    (the launch paths skip this check for such a self-managed agent). Stopping by default keeps an
    unlisted agent from silently running without the admin's models or provider. A config that
    names no agents blocks nothing.
    """
    # Local import: the agents package imports this module while it loads.
    from ucode.agents import TOOL_SPECS

    enabled = managed_enabled_tools(managed or {})
    if enabled and tool not in enabled:
        names = ", ".join(TOOL_SPECS[name]["display"] for name in enabled)
        raise RuntimeError(
            f"Your workspace's managed config doesn't enable {TOOL_SPECS[tool]['display']}. "
            f"Enabled: {names}. "
            f"Run `ug agents add {tool}` to use it self-managed."
        )


def managed_supplies_models(managed: dict | None, tool: str) -> bool:
    """True when the managed config already says which models ``tool`` should use.

    Lets the launch path skip Databricks model discovery, whose whole purpose is to find the models
    the config has now specified. Any of the following counts: a provider (the agent routes by
    header and pins no Databricks model), a ``default_model``, or at least one entry in the
    legacy ``models`` key. A static list (``sources``/``model_services``) alone doesn't count:
    Claude still needs discovery to pick a default when the config names none.
    """
    model_config = _agent_model_config(managed or {}, tool)
    if _str(model_config.get("model_provider_service")) or _str(model_config.get("default_model")):
        return True
    listed = _manifest_models(managed or {}, tool) if tool in PROVIDER_BUCKET_TOOLS else None
    if isinstance(listed, list) and bucket_by_provider(listed):
        # A list that buckets into at least one provider is complete for OpenCode and Kilo.
        return True
    models = model_config.get("models")
    if isinstance(models, dict):
        return any(_str(value) for value in models.values())
    if isinstance(models, list):
        return any(_str(item) for item in models)
    return False


def managed_provider_service(managed: dict, tool: str) -> str | None:
    """Return only the provider the managed config specifies for ``tool``, ignoring local state."""
    return _str(_agent_model_config(managed, tool).get("model_provider_service"))


def managed_unity_catalog_location(managed: dict, tool: str) -> str | None:
    """Return only the Unity Catalog model location managed config specifies for ``tool``."""
    return _str(_agent_model_config(managed, tool).get("unity_catalog_location"))


def managed_static_models(managed: dict, tool: str) -> list[str] | None:
    """The explicit model allow-list (``model_config.sources`` or ``model_services``) for ``tool``.

    Static curation: the launch path writes exactly these into the agent's picker allow-list
    (Claude's ``availableModels``/``modelPicker``, Codex's ``model_catalog_json``) instead of
    discovering the workspace's models. The order is the admin's; empty and non-string entries are
    dropped. None when unset. ``sources`` entries may be 4-part MPS model refs, used as-is."""
    return static_model_list(_agent_model_config(managed, tool)) or None


def _static_model_list_key(model_config: dict) -> str:
    """Prefer ``sources`` to the legacy ``model_services`` oneof."""
    return "sources" if "sources" in model_config else "model_services"


def static_model_list(model_config: dict) -> list[str]:
    """The static model list from one agent's ``model_config``: ``sources`` or the legacy
    ``model_services`` (a oneof). Empty and non-string entries are dropped; empty when unset."""
    models = model_config.get(_static_model_list_key(model_config))
    if not isinstance(models, list):
        return []
    return [model for model in (_str(item) for item in models) if model]


def set_static_model_list(model_config: dict, models: list[str]) -> None:
    """Write the static model list to the key it was read from (``sources`` over the legacy
    ``model_services``), so a reader of :func:`static_model_list` sees the written list."""
    model_config[_static_model_list_key(model_config)] = models


def expand_managed_model_sources(
    managed: dict,
    tool: str,
    workspace: str,
    get_token: Callable[[], str],
    *,
    fallbacks: dict[str, list[str]] | None = None,
    strict: bool = False,
) -> tuple[dict, dict[str, list[str]]]:
    sources = managed_static_models(managed, tool) or []
    wildcards = [source for source in sources if is_model_source_wildcard(source)]
    if tool not in SCHEMA_MODEL_CATALOGS or not wildcards:
        return managed, {}
    service = managed_provider_service(managed, tool) if tool in PROVIDER_MODELS_TOOLS else None
    whole_service = f"{service}.*" if service else None
    others = [source for source in sources if source != whole_service]
    expanded, live_expansions = resolve_model_sources(
        others, tool, workspace, get_token(), fallbacks=fallbacks, strict=strict
    )
    if whole_service in sources:
        # The launch reads the wildcard as every model of the service, listed or not, and lists them
        # itself, so outside `strict` a failed listing isn't fatal, and the entry keeps the list
        # from being empty. No allow-list is made from these ids.
        listed, live = resolve_model_sources(
            [whole_service], tool, workspace, get_token(), fallbacks=fallbacks, strict=strict
        )
        expanded = list(dict.fromkeys([whole_service, *listed, *expanded]))
        live_expansions.update(live)
    if not expanded:
        # Every wildcard failed to expand. An empty static list reads as unset, which would
        # silently replace the admin's allow-list with workspace discovery; fail closed instead.
        raise RuntimeError(
            f"Could not expand managed model sources ({', '.join(wildcards)}); refusing to fall "
            "back to workspace discovery. Check service access and compatible models, then retry."
        )
    managed = copy.deepcopy(managed)
    set_static_model_list(managed["enabled_agents"][tool]["model_config"], expanded)
    return managed, live_expansions


def managed_default_model(managed: dict, tool: str) -> str | None:
    """Return the model the managed config wants ``tool`` to launch on, if it names one.

    Distinct from the family slots :func:`managed_state_overrides` resolves: those set what each
    family shortcut maps to, while this is the model the session actually starts on. The launch path
    pins it explicitly, so the admin's choice holds even for agents that would otherwise pick their
    own default."""
    return _str(_agent_model_config(managed, tool).get("default_model"))


def managed_claude_family_models(managed: dict) -> dict[str, str] | None:
    """Claude family models explicitly authored by Coding Agent Config."""

    models = _manifest_models(managed, "claude")
    return cast("dict[str, str]", models) if isinstance(models, dict) else None


def managed_provider_family_models(managed: dict) -> dict[str, str] | None:
    """Claude's authored per-family models for launch, when a managed config routes it through a
    Model Provider Service.

    The launch path pins each ``ANTHROPIC_DEFAULT_<FAMILY>_MODEL`` from this so a *managed* launch
    uses exactly the versions the admin chose in ``ucode setup`` — rather than
    ``resolve_provider_models`` re-deriving "newest per family" from the service's live targets. It
    returns the manifest's own family slots (``{opus: id, sonnet: id, ...}``), i.e. what the wizard's
    per-family prompt authored.

    Falls back to the single ``default_model`` (mapped to its family) when the manifest carries no
    slots — the case where the service is ``allow_all_targets`` so setup could only ask for one
    overall default. Returns None when neither is present, leaving the launch path to its usual
    provider handling.

    TODO: when the service is ``allow_all_targets`` an admin can't enumerate a per-family choice yet.
    A list-models API for provider services would let the wizard offer the full catalog per family;
    until then the single default is the best the manifest can express.
    """
    from ucode.managed_setup import claude_family_for_model

    config = _agent_model_config(managed, "claude")
    slots: dict[str, str] = {}
    raw_slots = _as_dict(config.get("default_models_by_model_family"))
    for slot, family in _CLAUDE_FAMILY_SLOTS.items():
        model = _str(raw_slots.get(slot))
        if model:
            slots[family] = model
    if slots:
        return slots
    default_model = _str(config.get("default_model"))
    if default_model:
        family = claude_family_for_model(default_model)
        if family:
            return {family: default_model}
    return None


def recommended_agent(recommendation: dict | None, managed: dict) -> str | None:
    """The agent the budget tier recommends, or the config's ``default_agent`` when it names none.

    The server resolves the agent before the model, so a tier can move a developer to a cheaper
    agent without restating a model.
    """
    agent = _str(_as_dict(recommendation).get("agent"))
    return agent or _str(_as_dict(managed).get("default_agent"))


def managed_launch_model(managed: dict, recommendation: dict | None, tool: str) -> str | None:
    """The model the admin's policy wants ``tool`` to start on, or None.

    A budget recommendation supersedes the config's own ``default_model``, since it additionally
    reflects which spend tier the developer has reached — but only for the agent it was recommended
    for. A tier that moves the org to another agent names that agent's model, which the one being
    launched may not be able to serve.
    """
    recommended = _as_dict(recommendation)
    agent = _str(recommended.get("agent"))
    if agent is None or agent == tool:
        model = _str(recommended.get("model"))
        if model:
            return model
    return managed_default_model(managed, tool)


def resolve_state(managed: dict, state: dict, tool: str) -> dict:
    """Return a copy of ``state`` with ``tool``'s managed values layered on top.

    ``write_tool_config`` reads its models and provider out of the state dict it is handed, so
    handing it this resolved copy is what makes managed settings win. Each key the managed config
    displaces is recorded under :data:`~ucode.state.MANAGED_OVERLAY_KEY` with the developer's own
    value (None when they had none), which ``save_state`` swaps back before writing — so the admin's
    settings reach the generated agent config files without ``state.json`` losing what the developer
    configured. The two files are never merged on disk.
    """
    resolved = dict(state)
    overlay: dict[str, object] = {}
    for key, value in managed_state_overrides(managed, tool).items():
        if value != state.get(key):
            overlay[key] = state.get(key)
            resolved[key] = value
    if tool in PROVIDER_BUCKET_TOOLS and managed_unservable_models(managed, tool):
        # The developer's own models stay in state here, and only the machine-wide allow-list hides
        # them. One installed before `databricks-grok` existed doesn't cover that provider, so drop
        # its models rather than let them through.
        own = _as_dict(resolved.get("opencode_models"))
        if "grok" in own:
            overlay["opencode_models"] = state.get("opencode_models")
            resolved["opencode_models"] = {k: v for k, v in own.items() if k != "grok"}
    provider = managed_provider_service(managed, tool)
    if provider:
        providers = dict(_as_dict(state.get("provider_services")))
        if providers.get(tool) != provider:
            overlay["provider_services"] = state.get("provider_services")
            providers[tool] = provider
            resolved["provider_services"] = providers
    if overlay:
        resolved[MANAGED_OVERLAY_KEY] = overlay
    return resolved
