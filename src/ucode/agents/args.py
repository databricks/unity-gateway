"""Parsing helpers shared by coding-agent launchers."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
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
        index += 1
    return model


def has_explicit_model_arg(tool_args: list[str]) -> bool:
    """Return whether the harness receives a ``--model`` option before ``--``."""
    for arg in tool_args:
        if arg == "--":
            return False
        if arg in {"--model", "-m"} or arg.startswith("--model="):
            return True
    return False


def setting_sources_include_user(tool_args: list[str]) -> bool:
    """Whether Claude's last settings-sources option includes its user scope."""
    from ucode.smart_routing.claude_routing import CLAUDE_VALUE_OPTIONS

    sources: str | None = None
    index = 0
    while index < len(tool_args):
        arg = tool_args[index]
        if arg == "--":
            break
        if arg == "--setting-sources":
            if index + 1 < len(tool_args) and not tool_args[index + 1].startswith("-"):
                sources = tool_args[index + 1]
                index += 1
        elif arg.startswith("--setting-sources="):
            sources = arg.partition("=")[2]
        elif arg in CLAUDE_VALUE_OPTIONS and index + 1 < len(tool_args):
            index += 1
        index += 1
    return sources is None or "user" in {source.strip() for source in sources.split(",")}
