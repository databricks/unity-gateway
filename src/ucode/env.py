"""Shared environment flag parsing."""

import os
from collections.abc import Mapping

from ucode.constants import TRUE_ENV_VALUES


def env_bool(name: str, env: Mapping[str, str] | None = None) -> bool:
    return (os.environ if env is None else env).get(name, "").strip().lower() in TRUE_ENV_VALUES
