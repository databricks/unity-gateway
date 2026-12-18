"""Environment adapters, including compatibility with older shell scripts."""

from collections.abc import Mapping
from typing import Any

from .defaults import SETTING_TYPES, parse_value

PREFIX = "TINYLEDGER_"
LEGACY_NAMES = {"retry.max_attempts": "TL_RETRIES"}


def variable_name(key: str) -> str:
    return PREFIX + key.replace(".", "__").upper()


def read_environment(environ: Mapping[str, str]) -> dict[str, Any]:
    result = {}
    for key in SETTING_TYPES:
        primary = variable_name(key)
        legacy = LEGACY_NAMES.get(key)
        if primary in environ:
            raw = environ[primary]
        elif legacy is not None and legacy in environ:
            raw = environ[legacy]
        else:
            continue
        result[key] = parse_value(key, raw)
    return result


def known_variables() -> tuple[str, ...]:
    """Return supported names for diagnostic tooling, not ambient values."""
    names = [variable_name(key) for key in SETTING_TYPES]
    names.extend(LEGACY_NAMES.values())
    return tuple(sorted(names))
