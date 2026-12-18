"""Normalize independently supplied settings into an immutable snapshot."""

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .defaults import DEFAULTS, parse_value
from .env import read_environment
from .file import read_file


@dataclass(frozen=True)
class Settings:
    values: Mapping[str, Any]
    sources: Mapping[str, str]

    def get(self, key: str) -> Any:
        return self.values[key]

    def source_for(self, key: str) -> str:
        return self.sources[key]

    def section(self, name: str) -> dict[str, Any]:
        prefix = name + "."
        return {
            key[len(prefix):]: value
            for key, value in self.values.items()
            if key.startswith(prefix)
        }

    def as_dict(self) -> dict[str, Any]:
        return dict(self.values)


def _validate(values: dict[str, Any]) -> None:
    for key in ("retry.base_delay", "retry.max_delay"):
        if not math.isfinite(values[key]) or values[key] < 0:
            raise ValueError(f"{key} must be finite and non-negative")
    if values["retry.max_delay"] < values["retry.base_delay"]:
        raise ValueError("retry.max_delay must be at least retry.base_delay")
    if values["ledger.page_size"] < 1:
        raise ValueError("ledger.page_size must be positive")
    currency = values["ledger.currency"]
    if len(currency) != 3 or not currency.isascii() or not currency.isalpha():
        raise ValueError("ledger.currency must be a three-letter code")
    values["ledger.currency"] = currency.upper()
    if values["export.format"] not in {"csv", "json"}:
        raise ValueError("export.format must be csv or json")


def load_settings(
    file_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    cli_overrides: Mapping[str, Any] | None = None,
) -> Settings:
    values = dict(DEFAULTS)
    sources = {key: "default" for key in values}
    layers = (
        ("file", read_file(file_path)),
        ("env", read_environment(os.environ if environ is None else environ)),
        ("cli", cli_overrides or {}),
    )
    for source, layer in layers:
        for key, raw in layer.items():
            if raw is not None:
                values[key] = parse_value(key, raw)
                sources[key] = source
    _validate(values)
    return Settings(MappingProxyType(values), MappingProxyType(sources))
