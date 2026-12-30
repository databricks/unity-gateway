"""Parsing helpers shared by coding-agent launchers."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from ucode.agents.provider_models import ProviderModels
    from ucode.databricks import AnthropicModelCatalog


class CodexConfigCatalog(NamedTuple):
    path: Path
    models: list[str]


@dataclass(frozen=True)
class LaunchOptions:
    """Invocation-scoped options shared by agent launchers."""

    launch_smart_routing: bool = False
    user_pinned_model: str | None = None
    launch_model: str | None = None
    codex_config_catalog: CodexConfigCatalog | None = None
    claude_gateway_catalog: AnthropicModelCatalog | None = field(
        default=None, repr=False, compare=False
    )
    codex_managed_hooks: bool = False
    # A Model Provider Service's models by API, for agents whose `launch` reads it.
    provider_models: ProviderModels | None = None
    # The Model Provider Service this launch already fetched, for agents whose `launch` reads it.
    provider_service: dict | None = field(default=None, repr=False, compare=False)


def explicit_model_arg_value(tool_args: list[str]) -> str | None:
    """Return the last model selected before the harness's ``--`` separator."""
    model: str | None = None
    index = 0
    while index < len(tool_args):
        arg = tool_args[index]
        if arg == "--":
            break
        if arg in {"--model", "-m"}:
            if index + 1 < len(tool_args) and not tool_args[index + 1].startswith("-"):
                model = tool_args[index + 1]
                index += 1
        elif arg.startswith("--model="):
            value = arg.partition("=")[2]
            if value:
                model = value
        elif arg.startswith("-m") and len(arg) > 2:
            model = arg[2:].removeprefix("=") or model
        index += 1
    return model


def has_explicit_model_arg(tool_args: list[str]) -> bool:
    """Return whether the harness receives a ``--model`` option before ``--``."""
    for arg in tool_args:
        if arg == "--":
            return False
        if arg in {"--model", "-m"} or arg.startswith(("--model=", "-m")):
            return True
    return False


def with_model_arg(tool_args: list[str], selector: str) -> list[str]:
    """``tool_args`` with every ``--model`` before ``--`` replaced by one for ``selector``.

    Reads ``--model`` like ``explicit_model_arg_value``."""
    end = tool_args.index("--") if "--" in tool_args else len(tool_args)
    kept: list[str] = []
    index = 0
    while index < end:
        arg = tool_args[index]
        if arg in {"--model", "-m"}:
            index += 1 if index + 1 < end and not tool_args[index + 1].startswith("-") else 0
        elif not arg.startswith(("--model=", "-m")):
            kept.append(arg)
        index += 1
    return [*kept, "--model", selector, *tool_args[end:]]
