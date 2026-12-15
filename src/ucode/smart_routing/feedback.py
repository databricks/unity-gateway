"""Isaac feedback commands used by the native Codex launcher."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID, uuid4

from ucode.constants import (
    ISAAC_FEEDBACK_SAMPLING_DISABLED_ENV_VAR,
    ISAAC_LAUNCH_MODE_ENV_VAR,
    ISAAC_OMNI_LAUNCH_MODE,
    ISAAC_SMART_ROUTER_FEEDBACK_ENV_VAR,
    SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING_ENV_VAR,
)
from ucode.env import env_bool
from ucode.os_compatibility import subprocess_cross_os
from ucode.smart_routing.session_env import SESSION_ENV_VAR, effective_environment


def smart_router_feedback_required() -> bool:
    return (
        env_bool(ISAAC_SMART_ROUTER_FEEDBACK_ENV_VAR)
        and os.environ.get(SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING_ENV_VAR, "0") != "1"
        and os.environ.get(ISAAC_LAUNCH_MODE_ENV_VAR) != ISAAC_OMNI_LAUNCH_MODE
    )


def _isaac() -> str:
    executable = shutil.which("isaac")
    if not executable:
        raise RuntimeError("Isaac feedback is unavailable. Routing is unchanged.")
    return executable


def prepare_codex_feedback(env: Mapping[str, str]) -> str | None:
    try:
        result = subprocess_cross_os.run(
            [
                _isaac(),
                "feedback",
                "--inspect-target",
                "--harness",
                "codex",
                "--session-id",
                env["CODEX_THREAD_ID"],
            ],
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode:
            raise ValueError("Could not identify the feedback target.")
        target = json.loads(result.stdout)
        if not isinstance(target, dict) or target.get("session_id") != env["CODEX_THREAD_ID"]:
            raise ValueError("Invalid native feedback session.")
        turn_id = target.get("turn_id") or target.get("message_id")
        if turn_id is not None and not isinstance(turn_id, str):
            raise ValueError("Invalid native feedback task.")
        return turn_id
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Could not prepare feedback. Smart Router is still on.") from exc


class FeedbackUpload(Protocol):
    def poll(self) -> int | None: ...
    def wait(self, timeout: float | None = None) -> int: ...
    def kill(self) -> None: ...


def _start_feedback(args: list[str], env: Mapping[str, str], body: str) -> FeedbackUpload:
    options = (
        {"creationflags": subprocess.CREATE_NO_WINDOW}
        if sys.platform == "win32"
        else {"start_new_session": True}
    )
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stdin:
        stdin.write(body)
        stdin.seek(0)
        return subprocess_cross_os.popen(
            args,
            stdin=stdin,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            **options,
        )


def submit_codex_feedback(
    feedback_id: str,
    env: Mapping[str, str],
    *,
    reason: str,
    turn_id: str | None,
) -> FeedbackUpload:
    report_id = str(UUID(feedback_id))
    args = [
        _isaac(),
        "feedback",
        "--category",
        "smart-routing",
        "--harness",
        "codex",
        "--session-id",
        env["CODEX_THREAD_ID"],
        "--feedback-id",
        report_id,
        "--with-evidence",
        "--turn-id",
        turn_id or "no-prior-task",
    ]
    environment = effective_environment(env, agent="codex", strict=True)
    environment[SESSION_ENV_VAR] = ""
    return _start_feedback(args, environment, reason)


def queue_routing_off_observation(
    env: Mapping[str, str],
) -> Callable[[], None] | None:
    """Queue the pre-switch boundary and return a nonblocking success confirmation."""
    # Omni and SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING exempt the manual prompt.
    # Automatic evidence still requires these gates and Isaac's collection permissions.
    if not env_bool(ISAAC_SMART_ROUTER_FEEDBACK_ENV_VAR, env) or env_bool(
        ISAAC_FEEDBACK_SAMPLING_DISABLED_ENV_VAR, env
    ):
        return None
    try:
        session = env.get("CODEX_THREAD_ID")
        if not session:
            return None
        environment = effective_environment(env, agent="codex", strict=True)
        # Allocate once per transition; both handoffs and their retries keep this ID.
        # File timestamps and inode numbers can both repeat during a quick off/on/off.
        report_id = str(uuid4())
        environment[SESSION_ENV_VAR] = ""
        for key in (
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDECODE",
            "CODEX_CI",
            "CODEX_SANDBOX",
            "OPENCODE",
            "CURSOR_AGENT",
        ):
            environment.pop(key, None)
        environment["CODEX_THREAD_ID"] = session
        payload = {
            "schema_version": 1,
            "feedback_id": report_id,
            "harness": "codex",
            "session_id": session,
            "trigger": "smart_router_off",
            "occurred_at": datetime.now(UTC).isoformat(),
            "run_id": None,
        }
        # Isaac selects the prior task from the captured transcript, excluding
        # routing commands. An off command's turn ID is not that task's ID.
        executable = _isaac()

        def send(stage: str) -> None:
            try:
                _start_feedback(
                    [executable, "feedback", "--automatic-observation"],
                    environment,
                    json.dumps({**payload, "stage": stage}),
                )
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                logging.getLogger(__name__).debug(
                    "Could not queue routing-off observation (%s)", stage, exc_info=True
                )

        # Isaac accepts a standalone commit with this frozen pre-switch context,
        # so a failed preparation must not discard a successful off.
        send("prepare")
        return lambda: send("commit")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        # Collection must not prevent a user from disabling routing.
        logging.getLogger(__name__).debug(
            "Could not prepare routing-off observation", exc_info=True
        )
        return None


async def wait_for_feedback(process: FeedbackUpload, timeout: float = 120) -> bool:
    try:
        async with asyncio.timeout(timeout):
            while (exit_code := process.poll()) is None:
                await asyncio.sleep(0.1)
        return exit_code == 0
    except TimeoutError:
        with contextlib.suppress(OSError):
            process.kill()
        await asyncio.to_thread(process.wait)
        return False
