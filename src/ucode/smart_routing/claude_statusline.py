"""The optional savings segment consumed by Claude status-line commands.

Render the mod's existing estimate from its process-local environment. The status
line never authenticates, refreshes prices, recalculates savings, or calls a model.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from collections.abc import Mapping
from pathlib import Path

from ucode.config_io import atomic_write_json
from ucode.constants import (
    AGENT_CLAUDE,
    ENABLE_SMART_ROUTING_ENV_VAR,
    ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
)
from ucode.smart_routing.session_env import (
    CLAUDE_SESSION_ID_ENV_VAR,
    effective_environment,
    session_env_path,
)

ESTIMATE_ENV_VAR = "UCODE_CLAUDE_SAVINGS"
PUBLICATION_TTL_MS = 3000


def receipt_path(controls: Path) -> Path:
    return controls.with_suffix(".savings-rendered.json")


def _trusted_segment(segment: object, session_id: str, controls: Path, now: float) -> bool:
    """Accept only a fresh publication bound to this session and launch."""
    if not isinstance(segment, dict):
        return False
    expires = segment.get("expires_at")
    amount = segment.get("amount")
    activation = segment.get("activation")
    return (
        segment.get("version") == 1
        and segment.get("session_id") == session_id
        and segment.get("receipt") == str(receipt_path(controls))
        and isinstance(activation, str)
        and bool(activation)
        and type(segment.get("saved")) is bool
        and type(segment.get("pending", False)) is bool
        and segment.get("compact") is True
        and (type(expires) is float or type(expires) is int)
        and math.isfinite(expires)
        and now < expires <= now + PUBLICATION_TTL_MS
        and isinstance(amount, str)
        and re.fullmatch(r"<?\$(?:\d{1,3}(?:,\d{3})*|\d+)\.\d{2}", amount) is not None
    )


def render(payload: object, env: Mapping[str, str] | None = None) -> str:
    """Return a colored segment, or nothing when the estimate cannot be trusted."""
    try:
        if not isinstance(payload, dict):
            return ""
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return ""
        source = os.environ if env is None else env
        controls = session_env_path(source)
        if not controls.is_absolute():
            return ""
        segment = json.loads(source.get(ESTIMATE_ENV_VAR, ""))
        now = time.time() * 1000
        if not _trusted_segment(segment, session_id, controls, now):
            return ""
        active = effective_environment(
            {**source, CLAUDE_SESSION_ID_ENV_VAR: session_id}, agent=AGENT_CLAUDE, strict=True
        )
        if active.get(ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR) != "1" or not any(
            active.get(key) == "1"
            for key in (ENABLE_SMART_ROUTING_ENV_VAR, ENABLE_SUBAGENT_ROUTING_ENV_VAR)
        ):
            return ""
        # Renew while pending so a long request is not mistaken for reader loss.
        try:
            atomic_write_json(
                receipt_path(controls),
                {"session_id": session_id, "activation": segment["activation"], "rendered_at": now},
                create_parent=False,
            )
        except (OSError, ValueError, RuntimeError):
            pass
        if segment.get("pending", False):
            return ""
        label, background = ("savings", 42) if segment["saved"] else ("extra cost", 43)
        return f"\x1b[1;30;{background}m {label}: {segment['amount']} \x1b[0m"
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, OverflowError):
        return ""


def main() -> int:
    from ucode import tls

    tls.apply()
    try:
        payload = json.loads(sys.stdin.buffer.read(1024 * 1024))
    except (OSError, ValueError):
        return 0
    print(render(payload), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
