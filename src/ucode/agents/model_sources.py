"""Expand managed schema and provider wildcards into model IDs."""

from collections.abc import Callable

from ucode.agents.copilot import SYSTEM_AI_PREFIX, build_copilot_catalog, is_gemini_model
from ucode.databricks import (
    EVERY_API_PROVIDER_LISTING_TOOLS,
    get_model_provider_service,
    is_agent_model,
    list_anthropic_provider_models,
    list_anthropic_schema_models,
    list_codex_provider_models,
    list_codex_schema_models,
    list_model_service_entries,
    list_provider_service_models,
)
from ucode.ui import print_note, print_warning


def _copilot_schema_models(workspace: str, token: str, schema: str) -> tuple[list[str], str | None]:
    entries, reason = list_model_service_entries(workspace, token, parent_schema=schema)
    # Launch sees only ids, and discovery vouches for the `system.ai` ones alone, so it would drop
    # another schema's model that only this listing shows to be usable, Gemini models included: only
    # a listing shows they're on the Anthropic route.
    return [
        model.id
        for model in build_copilot_catalog(entries)
        if f"{schema}." == SYSTEM_AI_PREFIX or not (model.from_listing or is_gemini_model(model.id))
    ], reason


def _opencode_schema_models(
    workspace: str, token: str, schema: str
) -> tuple[list[str], str | None]:
    # Every agent model the schema lists, as discovery does; the provider buckets drop what they
    # can't route.
    entries, reason = list_model_service_entries(workspace, token, parent_schema=schema)
    return [entry.id for entry in entries if is_agent_model(entry.id)], reason


SCHEMA_MODEL_CATALOGS: dict[str, Callable[[str, str, str], tuple[list[str], str | None]]] = {
    "claude": list_anthropic_schema_models,
    "codex": list_codex_schema_models,
    "copilot": _copilot_schema_models,
    "opencode": _opencode_schema_models,
    "kilo": _opencode_schema_models,
}


# Provider wildcards pick the catalog by tool, not provider type: Claude models come from the
# Anthropic catalog and Codex models from the Codex catalog whatever the service speaks.
PROVIDER_MODEL_CATALOGS: dict[str, Callable[[str, str, str], tuple[list[str], str | None]]] = {
    "claude": list_anthropic_provider_models,
    "codex": list_codex_provider_models,
}


def is_model_source_wildcard(source: str) -> bool:
    parts = source.split(".")
    return len(parts) in (3, 4) and parts[-1] == "*" and all(p and "*" not in p for p in parts[:-1])


def _is_claude_target(service: str, model: str) -> bool:
    """Whether ``model``, a target of ``service`` with or without its prefix, is a Claude model."""
    return "claude" in model.removeprefix(f"{service}.").lower()


def _expand_wildcard_source(
    source: str, tool: str, workspace: str, token: str
) -> tuple[list[str], str | None]:
    source_name = source[:-2]
    if len(source.split(".")) == 3:
        return SCHEMA_MODEL_CATALOGS[tool](workspace, token, source_name)
    service, reason = get_model_provider_service(source_name, workspace, token)
    if service is None:
        return [], reason
    # For Claude and Codex, use the specific Claude and Codex discovery endpoints.
    # Otherwise, for other agents, fall back to the previous discovery methods.
    if tool in PROVIDER_MODEL_CATALOGS:
        targets, reason = PROVIDER_MODEL_CATALOGS[tool](workspace, token, source_name)
    else:
        targets, reason = list_provider_service_models(
            workspace,
            token,
            source_name,
            service.get("provider_type", ""),
            every_api=tool in EVERY_API_PROVIDER_LISTING_TOOLS,
        )
    return [
        target if target.startswith(f"{source_name}.") else f"{source_name}.{target}"
        for target in targets
    ], reason


def resolve_model_sources(
    sources: list[str],
    tool: str,
    workspace: str,
    token: str,
    *,
    fallbacks: dict[str, list[str]] | None = None,
    strict: bool = False,
) -> tuple[list[str], dict[str, list[str]]]:
    expanded: list[str] = []
    errors: list[str] = []
    lookups: dict[str, list[str]] = {}
    live: dict[str, list[str]] = {}
    for source in sources:
        if not is_model_source_wildcard(source):
            expanded.append(source)
            continue
        if source not in lookups:
            try:
                targets, reason = _expand_wildcard_source(source, tool, workspace, token)
            except RuntimeError as exc:
                targets, reason = [], str(exc)
            if targets:
                if reason:
                    # Only a Bedrock service's Claude or other-model listing can fail while the
                    # other lists models, so the models listed come from the half that worked.
                    # The failed half keeps what the last configure listed for it.
                    service = source[:-2]
                    listed_halves = {_is_claude_target(service, target) for target in targets}
                    kept = [
                        model
                        for model in (fallbacks or {}).get(source) or []
                        if _is_claude_target(service, model) not in listed_halves
                    ]
                    targets = list(dict.fromkeys([*targets, *kept]))
                    print_warning(
                        f"Some models of {source} may be missing: {reason}."
                        + (" Keeping the ones from the last configure." if kept else "")
                    )
                live[source] = list(targets)
            else:
                detail = f" ({reason})" if reason else ""
                prefix = f"Could not expand managed model source {source}{detail}; "
                fallback = (fallbacks or {}).get(source)
                if fallback:
                    targets = fallback
                    print_warning(prefix + "using the list from the last configure.")
                elif strict:
                    # An error fails the run once every source is tried; an empty wildcard is
                    # left out, with a note so the admin can tell it added nothing.
                    if reason:
                        errors.append(f"{source}: {reason}")
                    else:
                        print_note(f"{source} lists no {tool} models, so it adds none.")
                else:
                    print_warning(
                        prefix + "check service access and compatible models, then retry."
                    )
            lookups[source] = targets
        expanded.extend(lookups[source])
    if errors:
        raise RuntimeError(
            f"Could not expand managed model sources ({'; '.join(errors)}). "
            "Check service access and compatible models, then retry."
        )
    return list(dict.fromkeys(expanded)), live
