"""Parsing helpers shared by coding-agent launchers."""

from __future__ import annotations

import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ucode.databricks import AnthropicModelCatalog


@dataclass(frozen=True)
class LaunchOptions:
    """Invocation-scoped options shared by agent launchers."""

    launch_smart_routing: bool = False
    user_pinned_model: str | None = None
    launch_model: str | None = None
    codex_catalog_models: list[str] | None = None
    codex_catalog_arg: list[str] | None = None
    codex_catalog_disables_code_mode: bool = False
    codex_config_catalog_models: list[str] | None = None
    codex_config_catalog_path: Path | None = None
    claude_gateway_catalog: AnthropicModelCatalog | None = field(
        default=None, repr=False, compare=False
    )


def _codex_config_entries(tool_args: list[str]) -> Iterator[tuple[list[str], str | None]]:
    args = iter(tool_args)
    for arg in args:
        if arg == "--":
            yield [arg, *args], None
            return
        if arg in {"-c", "--config"}:
            entry = next(args, None)
            original = [arg, entry] if entry is not None else [arg]
        elif arg.startswith("--config="):
            entry = arg[len("--config=") :]
            original = [arg]
        elif arg.startswith("-c") and len(arg) > 2:
            entry = arg[2:].removeprefix("=")
            original = [arg]
        else:
            original, entry = [arg], None
        yield original, entry


def codex_config_arg(tool_args: list[str], name: str) -> tuple[str | None, list[str]]:
    """Return the last matching Codex config value and its original arguments."""
    value = None
    matching_args: list[str] = []
    for original, entry in _codex_config_entries(tool_args):
        if entry is None:
            continue
        key, separator, raw = entry.partition("=")
        if not separator or key.strip() != name:
            continue
        raw = raw.strip()
        try:
            parsed = tomllib.loads(f"value = {raw}")["value"]
        except tomllib.TOMLDecodeError:
            parsed = raw
        value = parsed if isinstance(parsed, str) else None
        matching_args = original
    return value, matching_args


def without_codex_config_arg(tool_args: list[str], name: str) -> list[str]:
    result: list[str] = []
    for original, entry in _codex_config_entries(tool_args):
        if entry is None or "=" not in entry or entry.partition("=")[0].strip() != name:
            result.extend(original)
    return result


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
