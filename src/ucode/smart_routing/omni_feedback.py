"""Apply Omnigent's Codex off switch when its UI has not collected feedback."""

from __future__ import annotations

import argparse
import os
import sys

from ucode import tls
from ucode.constants import ISAAC_LAUNCH_MODE_ENV_VAR, ISAAC_OMNI_LAUNCH_MODE
from ucode.smart_routing.feedback import queue_routing_off_observation
from ucode.smart_routing.session_env import (
    disable_session_routing,
    session_env_path,
    session_routing_enabled,
)


def main() -> int:
    tls.apply()
    parser = argparse.ArgumentParser(
        description="Turn off Smart Routing in Omnigent's Codex session."
    )
    parser.parse_args()
    if os.environ.get(ISAAC_LAUNCH_MODE_ENV_VAR) != ISAAC_OMNI_LAUNCH_MODE:
        parser.error("This command requires an Omnigent session.")
    try:
        changed = False
        controls = session_env_path()
        try:
            enabled = session_routing_enabled(controls)
        except (OSError, ValueError) as exc:
            raise RuntimeError(
                f"Could not read Smart Router session controls at {controls}. "
                "Check that the launcher can access a valid controls file."
            ) from exc
        if enabled:
            confirm = queue_routing_off_observation(os.environ)
            changed = disable_session_routing(env=os.environ)
            if changed and confirm is not None:
                confirm()
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    # Omnigent recognizes the existing CLI reply; avoid terminal-width wrapping.
    state = "off" if changed else "already off"
    print(f"+ Smart Router is {state} for this session")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
