"""Build managed Codex catalogs using destination identities and bundled native metadata."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from time import monotonic

from ucode.codex_config import ModelVisibility
from ucode.constants import (
    CODEX_HOSTED_MODELS,
    GPT_FALLBACK_EFFORTS,
    PRE_REASONING_GPT_PREFIXES,
    match_codex_hosted_model,
)
from ucode.databricks import (
    bare_model_name,
    custom_model_services,
    get_model_service,
    model_service_destination_models,
)
from ucode.os_compatibility import subprocess_cross_os
from ucode.smart_routing.codex_routing import codex_model_id
from ucode.string_utils import model_picker_label
from ucode.ui import print_warning

_TIMEOUT_SECONDS = 30
_SERVICE_LOOKUP_SECONDS = 5
_DEFAULT_CONTEXT_WINDOW = 200_000


def _reasoning_levels(efforts) -> list[dict]:
    return [
        {"effort": effort, "description": f"{effort.capitalize()} reasoning"} for effort in efforts
    ]


class CodexNotInstalledError(RuntimeError):
    """The Codex CLI is missing, so its native model metadata can't be read.

    A distinct type lets configure degrade only on the missing-binary case: any other catalog
    failure still blocks, because its settings must not silently drop the model list.
    """


_HOSTED_DEFAULTS = {
    "input_modalities": ["text"],
    "context_window": _DEFAULT_CONTEXT_WINDOW,
    "max_context_window": _DEFAULT_CONTEXT_WINDOW,
    "default_reasoning_level": "medium",
    "supported_reasoning_levels": _reasoning_levels(GPT_FALLBACK_EFFORTS),
    "default_reasoning_summary": "none",
    "supports_image_detail_original": False,
    "supports_search_tool": False,
    "supports_experimental_context": False,
    "web_search_tool_type": "text",
    "multi_agent_version": None,
    "tool_mode": None,
    "use_responses_lite": False,
    "experimental_supported_tools": [],
    "support_verbosity": False,
    "default_verbosity": None,
    "additional_speed_tiers": [],
    "service_tiers": [],
    "availability_nux": None,
    "comp_hash": None,
    "upgrade": None,
}


def enable_desktop_collaboration(catalog: dict) -> bool:
    # Desktop has no CLI launch overlay to expose plaintext v2 spawns in code mode.
    changed = False
    for model in catalog["models"]:
        if (
            model.get("multi_agent_version") == "v2"
            and model.get("tool_mode") == "code_mode_only"
            and model.get("multi_agent_tools_in_code_mode") is not True
        ):
            model["multi_agent_tools_in_code_mode"] = True
            changed = True
    return changed


def _native_alias_key(slug: str) -> str:
    # Reuse Codex's known gateway/legacy GPT aliases. Arbitrary UC service
    # names do not establish which underlying model serves them.
    return (
        codex_model_id(slug)
        .removeprefix("system.ai.")
        .removeprefix("databricks-")
        .replace(".", "-")
    )


def _dotted_provider_gpt(slug: str) -> str | None:
    """The bare GPT id a dotted provider-namespace route (e.g. ``us.openai.gpt-6.1-sol``)
    resolves to, or None for any other name shape. Version dots are not separators."""
    namespace = re.split(r"\.(?!\d)", slug.lower())[:-1]
    is_provider_model = (
        len(namespace) >= 3
        or namespace == ["openai"]
        or (
            len(namespace) == 2
            and namespace[0] in {"us", "eu", "apac", "au", "jp", "global"}
            and namespace[1] == "openai"
        )
    )
    if not is_provider_model:
        return None
    bare = bare_model_name(slug)
    return bare if bare.startswith("gpt-") else None


def _model_key(slug: str) -> str:
    if "/" in slug:
        bare = bare_model_name(slug)
        if bare.startswith("gpt-"):
            slug = bare
    else:
        dotted = _dotted_provider_gpt(slug)
        if dotted is not None:
            slug = dotted
    return _native_alias_key(slug)


def _fallback_metadata(
    name: str, model_id: str, bundled_models: list[dict], warn: Callable[[str], None] | None
) -> dict:
    key = _model_key(model_id)
    missing_gpt = key.startswith("gpt-")
    if missing_gpt and warn is not None:
        warn(
            f"Codex is missing metadata for managed GPT model '{model_id}', so UG is "
            "falling back to default metadata. Try updating Codex with `ug codex update`."
        )
    baseline = next((m for m in bundled_models if m.get("tool_mode") is None), None)
    if baseline is None:
        raise RuntimeError(
            f"Codex has no ordinary-tool bundled model to base '{name}' on. Upgrade or reinstall Codex."
        )
    model = copy.deepcopy(baseline)
    model.update(copy.deepcopy(_HOSTED_DEFAULTS))
    # Pre-GPT-5 models reject reasoning efforts, so they keep the none-only default.
    if missing_gpt and key.startswith(PRE_REASONING_GPT_PREFIXES):
        model.update(
            default_reasoning_level="none",
            supported_reasoning_levels=[
                {"effort": "none", "description": "Default model behavior"}
            ],
        )
    hosted = match_codex_hosted_model(model_id, CODEX_HOSTED_MODELS)
    if hosted:
        model.update(
            input_modalities=list(hosted.modalities),
            context_window=hosted.context_window,
            max_context_window=hosted.context_window,
            default_reasoning_level=hosted.default_effort,
            supported_reasoning_levels=_reasoning_levels(hosted.efforts),
        )
    if (model.get("auto_compact_token_limit") or 0) > model["context_window"]:
        model["auto_compact_token_limit"] = model["context_window"]
    model["description"] = f"{name} served on the Databricks Unity Gateway."
    model["display_name"] = model_picker_label(name)
    return model


def _shared_metadata(name: str, model: dict, destinations: list[dict]) -> dict:
    """Use ordinary tools and capabilities supported by every destination."""
    efforts = [
        level["effort"]
        for level in destinations[0]["supported_reasoning_levels"]
        if all(
            any(other["effort"] == level["effort"] for other in item["supported_reasoning_levels"])
            for item in destinations[1:]
        )
    ]
    if not efforts:
        raise RuntimeError(
            f"Model service '{name}' has no reasoning effort supported by every destination. "
            "Use separate model services for incompatible models."
        )
    defaults = {item.get("default_reasoning_level") for item in destinations}
    default = next(iter(defaults)) if len(defaults) == 1 else None
    if default not in efforts:
        default = "medium" if "medium" in efforts else efforts[0]
    model["supported_reasoning_levels"] = _reasoning_levels(efforts)
    model["default_reasoning_level"] = default
    for field in (
        "input_modalities",
        "additional_speed_tiers",
        "service_tiers",
        "experimental_supported_tools",
    ):
        model[field] = [
            value
            for value in destinations[0].get(field, [])
            if all(value in item.get(field, []) for item in destinations[1:])
        ]
    if not model["input_modalities"]:
        raise RuntimeError(
            f"Model service '{name}' has no input modality supported by every destination. "
            "Use separate model services for incompatible models."
        )
    for field in ("context_window", "max_context_window"):
        model[field] = min(
            item.get(field) or item.get("context_window") or _DEFAULT_CONTEXT_WINDOW
            for item in destinations
        )
    if (model.get("auto_compact_token_limit") or 0) > model["context_window"]:
        model["auto_compact_token_limit"] = model["context_window"]
    model["effective_context_window_percent"] = min(
        item.get("effective_context_window_percent") or 95 for item in destinations
    )
    for field in (
        "supports_image_detail_original",
        "supports_search_tool",
        "supports_experimental_context",
        "support_verbosity",
        "use_responses_lite",
        "supports_reasoning_effort_updates",
    ):
        if field in model:
            model[field] = all(item.get(field, False) for item in destinations)
    if "image" not in model["input_modalities"]:
        model["supports_image_detail_original"] = False
    for field in ("node_repl_disabled", "node_repl_auto_review_required"):
        if field in model:
            model[field] = any(item.get(field, False) for item in destinations)
    model["default_verbosity"] = "medium" if model.get("support_verbosity") else None
    if "default_service_tier" in model:
        model["default_service_tier"] = None
    return model


def build_codex_catalog(
    bundled_models: list[dict],
    names: list[str],
    *,
    warn: Callable[[str], None] | None = None,
    model_ids: dict[str, list[str]] | None = None,
) -> dict:
    """Copy native presets or derive generic compatibility defaults, in admin order.

    Preserve all native metadata (including unknown future fields), except picker
    slug/visibility/order and custom-service labels. Custom services and models without native
    metadata use their unqualified name, or the full id when labels collide. Only requested slugs are visible.
    Hidden aliases cover every system-service destination and native GPT-ID translation.
    The first destination retains service metadata; additional destinations use their own
    bundled metadata when known, otherwise the service metadata.
    """
    by_slug = {model["slug"]: model for model in bundled_models}
    by_key = {_model_key(slug): model for slug, model in by_slug.items()}
    models = []
    for name in dict.fromkeys(names):
        targets = list(
            {
                _model_key(target): target for target in ((model_ids or {}).get(name) or [name])
            }.values()
        )
        destinations = []
        for model_id in targets:
            native = by_slug.get(model_id) or by_key.get(_model_key(model_id))
            destinations.append(
                copy.deepcopy(native)
                if native is not None
                else _fallback_metadata(name, model_id, bundled_models, warn)
            )
        model = destinations[0]
        if len(destinations) > 1:
            model = _shared_metadata(
                name, _fallback_metadata(name, name, bundled_models, None), destinations
            )
        if name in (model_ids or {}):
            model["display_name"] = model_picker_label(name)
        elif native is not None and name not in by_slug and _dotted_provider_gpt(name) is not None:
            # A dotted provider route resolves native metadata from its bare GPT id alone;
            # like an unknown route's fallback, it keeps its own picker label.
            model["display_name"] = model_picker_label(name)
        model.update(
            slug=name,
            visibility=ModelVisibility.LIST,
            supported_in_api=True,
            priority=len(models),
        )
        models.append(model)
    labels = [model["display_name"] for model in models]
    for model in models:
        # Readable labels may collide across catalogs/schemas; the full id is unique.
        if labels.count(model["display_name"]) > 1:
            model["display_name"] = model["slug"]
    requested = set(names)
    aliases = {}
    for model in models:
        candidates = [(codex_model_id(model["slug"]), model)]
        targets = (model_ids or {}).get(model["slug"], [])
        # Destination lookup preserves primary order, then error and budget fallbacks.
        for index, target in enumerate(targets):
            if not target.startswith("system.ai."):
                continue
            source = model
            if index > 0:
                source = by_slug.get(target) or by_key.get(_model_key(target)) or model
            candidates.extend((slug, source) for slug in (target, codex_model_id(target)))
        for alias_slug, source in candidates:
            if alias_slug == model["slug"] or alias_slug in requested:
                continue
            alias = copy.deepcopy(source)
            alias.update(slug=alias_slug, visibility=ModelVisibility.HIDE)
            aliases.setdefault(alias_slug, alias)
    models.extend(aliases.values())
    return {"models": models}


def _run_catalog_command(
    binary: str, args: list[str], home: str
) -> subprocess.CompletedProcess[str]:
    return subprocess_cross_os.run(
        [binary, *args],
        env={**os.environ, "CODEX_HOME": home},
        cwd=home,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=_TIMEOUT_SECONDS,
        check=True,
    )


def _validate_codex_catalog_in_home(binary: str, catalog: dict, home: str) -> None:
    candidate = Path(home) / "catalog.json"
    candidate.write_text(json.dumps(catalog), encoding="utf-8")
    _run_catalog_command(
        binary,
        [
            "-c",
            f"model_catalog_json={json.dumps(str(candidate))}",
            "debug",
            "models",
        ],
        home,
    )


def validate_codex_catalog(binary: str, catalog: dict) -> None:
    """Validate a candidate catalog with the selected Codex binary in isolation."""
    try:
        with tempfile.TemporaryDirectory(prefix="ug-codex-catalog-") as home:
            _validate_codex_catalog_in_home(binary, catalog, home)
    except (OSError, TypeError, ValueError, subprocess.SubprocessError):
        raise RuntimeError(
            "Could not load the Codex model catalog with the selected Codex binary. "
            "Update Codex and retry `ug codex`."
        ) from None


def _model_service_model_ids(
    names: list[str],
    workspace: str | None,
    get_token: Callable[[], str] | None,
) -> dict[str, list[str]]:
    services = list(dict.fromkeys(custom_model_services(names)))
    if not services or not workspace or get_token is None:
        return {}
    try:
        token = get_token()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        print_warning(
            "Could not authenticate to resolve Codex model-service metadata. "
            "Using generic compatibility metadata; check your workspace login."
        )
        return {}
    model_ids = {}
    deadline = monotonic() + _SERVICE_LOOKUP_SECONDS
    for name in services:
        remaining = deadline - monotonic()
        service, reason = (
            get_model_service(name.removesuffix("[1m]"), workspace, token, timeout=remaining)
            if remaining > 0
            else (None, "metadata lookup time budget exhausted")
        )
        targets = model_service_destination_models(service) if service is not None else None
        if targets:
            model_ids[name] = targets
        else:
            detail = reason or "destinations do not expose backing model identities"
            print_warning(
                f"Could not resolve Codex metadata for model service '{name}': {detail}. "
                "Using generic compatibility metadata; check the service's routing configuration."
            )
    return model_ids


def _catalog_build_error() -> RuntimeError:
    return RuntimeError(
        "Could not build the Codex model catalog locally. "
        "Upgrade the active Codex installation and verify "
        "`codex debug models --bundled` works, then retry. "
        "Gateway discovery was not used."
    )


def prepare_codex_catalog(
    binary: str,
    names: list[str],
    *,
    workspace: str | None = None,
    get_token: Callable[[], str] | None = None,
    include_bundled: bool = False,
) -> dict:
    """Resolve custom services' destinations, then extract and validate native metadata.

    --bundled bypasses discovery. Validation reads an explicit local catalog.
    Both commands run outside user/project config in a disposable CODEX_HOME.
    Failure blocks configuration rather than falling back to remote Codex discovery.
    Routing without a scoped catalog retains the native menu and adds missing router models.
    """
    model_ids = _model_service_model_ids(names, workspace, get_token)
    try:
        with tempfile.TemporaryDirectory(prefix="ug-codex-catalog-") as home:
            result = _run_catalog_command(binary, ["debug", "models", "--bundled"], home)
            payload = json.loads(result.stdout)
            bundled = payload.get("models") if isinstance(payload, dict) else None
            if (
                not isinstance(bundled, list)
                or not bundled
                or not all(
                    isinstance(model, dict) and isinstance(model.get("slug"), str) and model["slug"]
                    for model in bundled
                )
            ):
                raise ValueError("invalid bundled model catalog")
            if include_bundled:
                native_keys = {_native_alias_key(model["slug"]) for model in bundled}
                names = [name for name in names if _native_alias_key(name) not in native_keys]
            fallback_warnings: list[str] = []
            catalog = build_codex_catalog(
                bundled, names, warn=fallback_warnings.append, model_ids=model_ids
            )
            if include_bundled:
                native_slugs = {model["slug"] for model in bundled}
                catalog["models"] = [
                    model for model in catalog["models"] if model["slug"] not in native_slugs
                ]
                priority = max(model.get("priority", 0) for model in bundled) + 1
                for offset, model in enumerate(catalog["models"]):
                    model["priority"] = priority + offset
                catalog["models"] = [*bundled, *catalog["models"]]
            _validate_codex_catalog_in_home(binary, catalog, home)
    except FileNotFoundError as exc:
        # Only a binary PATH can't resolve is "not installed". A `codex` that exists but
        # fails to launch — for example a shim whose shebang names a missing absolute
        # interpreter — is a real catalog failure, which configure must not silently degrade
        # under --skip-installs.
        if shutil.which(binary) is not None:
            raise _catalog_build_error() from exc
        raise CodexNotInstalledError(
            "Codex is not installed (`codex` was not found). Install Codex (or put it on "
            "PATH) and retry `ug configure`."
        ) from exc
    except (OSError, TypeError, ValueError, subprocess.SubprocessError):
        raise _catalog_build_error() from None
    for message in fallback_warnings:
        print_warning(message)
    return catalog
