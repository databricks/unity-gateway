"""Collect bounded OpenCode lifecycle metadata without saving native log contents."""

import json
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from ucode.constants import AI_GATEWAY_REQUEST_TAGS_ENV_VAR
from ucode.os_compatibility import subprocess_cross_os


def _valid(value, pattern):
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _native_events(stderr):
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    events = []
    for line in (stderr or "").splitlines():
        match = re.fullmatch(
            r"timestamp=([0-9T:.Z+-]{1,35}) level=(?:INFO|ERROR) run=[0-9a-f]{1,64} "
            r"message=(created|loop|failed)(?: .*)?",
            line,
        )
        if not match:
            continue
        timestamp, event = match.groups()
        session_match = re.search(r"(?:^| )(?:id|session\.id)=(ses_[A-Za-z0-9]{1,80})(?: |$)", line)
        error_match = re.search(
            r' error="?(ProviderModelNotFoundError|TimeoutError|AbortError|NetworkError|'
            r'AuthenticationError|RateLimitError)(?=[:" ])',
            line,
        )
        events.append(
            {
                "event": event,
                "at": timestamp,
                "session_id": session_match.group(1) if session_match else None,
                "error_type": error_match.group(1) if error_match else None,
            }
        )
        if len(events) == 50:
            break
    return events


def opencode_succeeded(result):
    return result.returncode == 0 and bool(result.stdout.strip())


def _bytes_count(value):
    return len(value.encode("utf-8")) if isinstance(value, str) else len(value or b"")


def _record(env, provider, model, started_at, started, outcome, stdout, stderr):
    try:
        try:
            tags = json.loads(env.get(AI_GATEWAY_REQUEST_TAGS_ENV_VAR, "{}"))
        except (TypeError, ValueError):
            tags = {}
        case_id = (
            _valid(tags.get("ug_ci_case"), r"[0-9a-f]{24}") if isinstance(tags, dict) else None
        )
        run_id = _valid(env.get("GITHUB_RUN_ID"), r"[0-9]{1,20}")
        attempt = _valid(env.get("GITHUB_RUN_ATTEMPT"), r"[0-9]{1,10}")
        server = _valid(env.get("GITHUB_SERVER_URL"), r"https://[A-Za-z0-9.-]{1,253}")
        repo = _valid(env.get("GITHUB_REPOSITORY"), r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
        run_url = f"{server}/{repo}/actions/runs/{run_id}" if server and repo and run_id else None
        row = {
            "test": "tests/test_e2e.py::TestOpencodeLaunch::test_launch_opencode_per_model",
            "case_id": case_id,
            "provider": _valid(provider, r"[a-z-]{1,32}"),
            "model": _valid(model, r"[A-Za-z0-9._-]{1,120}"),
            "started_at": started_at,
            "finished_at": datetime.now(UTC).isoformat(),
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "outcome": outcome,
            "stdout_bytes": _bytes_count(stdout),
            "stderr_bytes": _bytes_count(stderr),
            "native_events": _native_events(stderr),
            "run_url": run_url,
            "run_attempt": attempt,
            "sha": _valid(env.get("GITHUB_SHA"), r"[0-9a-fA-F]{40}"),
            "opencode_version": _valid(
                env.get("UG_CI_OPENCODE_VERSION"), r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}"
            ),
            "unavailable": ["job_url", "dispatch", "first_response", "request_id", "trace_id"],
        }
        serialized = json.dumps(row)
        print(f"OpenCode diagnostics: {serialized}", file=sys.stderr, flush=True)
        if env.get("GITHUB_ACTIONS") == "true" and env.get("RUNNER_TEMP"):
            with (Path(env["RUNNER_TEMP"]) / "opencode-launch-diagnostics.jsonl").open(
                "a", encoding="utf-8"
            ) as output:
                output.write(serialized + "\n")
    except (OSError, TypeError, ValueError):
        # Diagnostic collection must not replace the test result.
        pass


def run_opencode(command, env, timeout, provider, model):
    started_at = datetime.now(UTC).isoformat()
    started = time.monotonic()
    try:
        result = subprocess_cross_os.run(
            command,
            env=env,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
    except subprocess.TimeoutExpired as error:
        _record(env, provider, model, started_at, started, "timeout", error.stdout, error.stderr)
        raise
    if not opencode_succeeded(result):
        _record(env, provider, model, started_at, started, "failed", result.stdout, result.stderr)
    return result
