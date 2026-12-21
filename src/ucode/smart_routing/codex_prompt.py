"""Fast path for the native Codex prompt hook. Ordinary prompts do no disk or network I/O."""

from __future__ import annotations

import json
import sys


def dispatch(argv: list[str]) -> bool:
    """Handle just the installed argv shape. Leave help and errors to the CLI."""
    if (
        len(argv) not in (2, 4)
        or argv[0] != "--host"
        or (len(argv) == 4 and argv[2] != "--workspace-id")
    ):
        return False
    try:
        raw = sys.stdin.buffer.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            return True
        event = json.loads(raw)
        if not isinstance(event, dict) or event.get("hook_event_name") != "UserPromptSubmit":
            return True
        prompt = event.get("prompt")
        if not isinstance(prompt, str) or not prompt.lstrip().startswith(
            ("$smart-router", "[$smart-router](")
        ):
            return True
        from ucode.smart_routing.native_codex import route
        from ucode.workspace import pin

        host, workspace_id = argv[1], argv[3] if len(argv) == 4 else None
        if workspace_id:
            pin(host, workspace_id)
        if result := route(event, host, workspace_id):
            sys.stdout.write(json.dumps(result))
    except (OSError, ValueError, TypeError, RuntimeError, RecursionError):
        pass  # An unavailable session control must never interrupt a prompt.
    return True
