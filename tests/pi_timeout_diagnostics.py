"""Retain bounded process-state evidence for Pi launch timeouts."""

import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path

from ucode.constants import AI_GATEWAY_REQUEST_TAGS_ENV_VAR
from ucode.os_compatibility import subprocess_cross_os
from ucode.telemetry import agent_version

# Pi added `--no-mcp` in 1.0.4; older Pi rejects it as an unknown option. Before 1.0.4
# MCP is either absent or a built-in extension that `--no-extensions` already disables.
PI_NO_MCP_MIN_VERSION = (1, 0, 4)


def _validated(value, pattern):
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _case_id(env):
    try:
        tags = json.loads(env.get(AI_GATEWAY_REQUEST_TAGS_ENV_VAR, "{}"))
    except (TypeError, ValueError):
        return None
    return _validated(tags.get("ug_ci_case"), r"[0-9a-f]{24}") if isinstance(tags, dict) else None


def _snapshot(started, process):
    try:
        status = process.poll()
        return {
            "at": datetime.now(UTC).isoformat(),
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "process_alive": status is None,
            "exit_code": status,
        }
    except Exception:
        return {"at": None, "elapsed_seconds": None, "process_alive": None, "exit_code": None}


def _socket_ids(fds):
    sockets = set()
    partial = False
    for fd in fds:
        try:
            target = os.readlink(fd)
        except FileNotFoundError:
            partial = True
            continue
        match = re.fullmatch(r"socket:\[([0-9]+)\]", target)
        if match:
            sockets.add(match.group(1))
    return sockets, partial


def _linux_timeout_state(pid):
    """Return aggregate process and TCP state, never addresses or process arguments."""
    if sys.platform != "linux":
        return None
    try:
        processes = [pid]
        sockets = set()
        partial = False
        for current in processes:
            root = Path("/proc") / str(current)
            try:
                threads = list(islice((root / "task").iterdir(), 33))
                fds = list(islice((root / "fd").iterdir(), 257))
            except FileNotFoundError:
                partial = True
                continue
            if len(threads) > 32 or len(fds) > 256:
                return None
            for thread in threads:
                try:
                    children = (thread / "children").read_text().split()
                except FileNotFoundError:
                    partial = True
                    continue
                for child in children:
                    child_pid = int(child)
                    if child_pid not in processes:
                        processes.append(child_pid)
                        if len(processes) > 16:
                            return None
            observed_sockets, missing_fd = _socket_ids(fds)
            sockets.update(observed_sockets)
            partial |= missing_fd
        tcp = {"established": 0, "connecting": 0, "other": 0}
        # /proc/<pid>/net covers the parent's network namespace, not necessarily every child.
        for name in ("tcp", "tcp6"):
            with (Path("/proc") / str(pid) / "net" / name).open() as table:
                next(table)
                for index, line in enumerate(table):
                    if index >= 10000:
                        return None
                    fields = line.split()
                    if fields[9] in sockets:
                        state = fields[3]
                        category = (
                            "established"
                            if state == "01"
                            else "connecting"
                            if state == "02"
                            else "other"
                        )
                        tcp[category] += 1
        return {
            "descendants": len(processes) - 1,
            "sockets": len(sockets),
            "tcp": tcp,
            "partial": partial,
        }
    except Exception:
        return None


def _byte_count(output):
    if isinstance(output, str):
        return len(output.encode("utf-8"))
    return len(output) if isinstance(output, bytes) else None


def _record(
    env, event, started, family, model, process=None, stdout=None, stderr=None, snapshot=None
):
    try:
        if env.get("GITHUB_ACTIONS") != "true" or not env.get("RUNNER_TEMP"):
            return
        run_id = _validated(env.get("GITHUB_RUN_ID"), r"[0-9]{1,20}")
        attempt = _validated(env.get("GITHUB_RUN_ATTEMPT"), r"[0-9]{1,10}")
        server = _validated(env.get("GITHUB_SERVER_URL"), r"https://[A-Za-z0-9.-]{1,253}")
        repo = _validated(
            env.get("GITHUB_REPOSITORY"), r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}"
        )
        run_url = f"{server}/{repo}/actions/runs/{run_id}" if server and repo and run_id else None
        if run_url and attempt:
            run_url += f"/attempts/{attempt}"
        if snapshot is None:
            if process is not None:
                snapshot = _snapshot(started, process)
            else:
                snapshot = {
                    "at": datetime.now(UTC).isoformat(),
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                    "process_alive": None,
                    "exit_code": None,
                }
        row = {
            "event": event,
            "test": "tests/test_e2e.py::TestPiLaunch::test_launch_pi_per_model",
            **snapshot,
            "case_id": _case_id(env),
            "family": _validated(family, r"(?:gemini|codex|oss|claude-[a-z]{1,15})"),
            "model": _validated(model, r"(?:system\.ai\.|databricks-)[a-zA-Z0-9._-]{1,100}"),
            "pid": process.pid if process else None,
            "stdout_bytes": _byte_count(stdout),
            "stderr_bytes": _byte_count(stderr),
            "run_id": run_id,
            "run_attempt": attempt,
            "job": "e2e-shards" if env.get("GITHUB_JOB") == "e2e-shards" else None,
            "github_sha": _validated(env.get("GITHUB_SHA"), r"[0-9a-fA-F]{40}"),
            "run_url": run_url,
            "job_url": None,
            "pi_version": _validated(
                env.get("UG_CI_PI_VERSION"),
                r"[0-9]{1,6}(?:\.[0-9]{1,6}){2}(?:[-+][A-Za-z0-9.-]{1,50})?",
            ),
            "python_version": ".".join(str(part) for part in sys.version_info[:3]),
            "node_version": None,
            "session_id": None,
            "request_id": None,
            "trace_id": None,
            "dispatch": None,
            "first_response": None,
        }
        with (Path(env["RUNNER_TEMP"]) / "pi-launch-diagnostics.jsonl").open(
            "a", encoding="utf-8"
        ) as output:
            output.write(json.dumps(row) + "\n")
    except Exception:
        # Capture must not alter the test's outcome.
        pass


def _workspace_input_rate_limited(result):
    if result.returncode == 0 or result.stdout.strip():
        return False
    try:
        error = json.loads(result.stderr)
    except ValueError:
        return False
    return (
        isinstance(error, dict)
        and error.get("error_code") == "REQUEST_LIMIT_EXCEEDED"
        and isinstance(error.get("message"), str)
        and "Exceeded workspace input tokens per minute rate limit" in error["message"]
    )


def pi_validation_flags(pi_version):
    """Flags that keep a validation prompt free of side effects on this Pi version."""
    match = re.match(r"(\d+)\.(\d+)\.(\d+)", pi_version or "")
    supports_no_mcp = match is None or tuple(map(int, match.groups())) >= PI_NO_MCP_MIN_VERSION
    return [
        "--no-tools",
        "--no-extensions",
        *(["--no-mcp"] if supports_no_mcp else []),
        "--no-session",
    ]


def run_pi_validation(command, env, timeout, family, model):
    # A retry must not replay tools, extension hooks, MCP calls, or a persisted session.
    # Give a cold `pi --version` longer than agent_version's 2s default: a timeout reads as
    # "unknown", which would pass `--no-mcp` to a Pi that may not accept it.
    pi_version = env.get("UG_CI_PI_VERSION") or agent_version(command[0], timeout=30)
    command = [*command, *pi_validation_flags(pi_version)]
    result = run_pi(command, env, timeout, family, model)
    if _workspace_input_rate_limited(result):
        print("Pi validation hit the workspace input token rate limit; retrying in 65s", flush=True)
        time.sleep(65)
        return run_pi(command, env, timeout, family, model)
    return result


def run_pi(command, env, timeout, family, model):
    started = time.monotonic()
    observer = Path(__file__).with_name("pi_http_diagnostics.cjs")
    if env.get("GITHUB_ACTIONS") == "true" and env.get("RUNNER_TEMP") and observer.is_file():
        env = {
            **env,
            "NODE_OPTIONS": (
                f"{env.get('NODE_OPTIONS', '')} "
                f"--require={json.dumps(observer.as_posix(), ensure_ascii=False)}"
            ),
            "UG_PI_HTTP_DIAGNOSTICS_DIR": env["RUNNER_TEMP"],
            "UG_PI_HTTP_CASE_ID": _case_id(env) or "unavailable",
            "UG_PI_HTTP_ORIGINAL_NODE_OPTIONS": env.get("NODE_OPTIONS", ""),
            "UG_PI_HTTP_NODE_OPTIONS_WAS_SET": "1" if "NODE_OPTIONS" in env else "0",
        }
    try:
        process = subprocess_cross_os.popen(
            command,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError:
        _record(env, "spawn_error", started, family, model)
        raise
    with process:
        spawned = _snapshot(started, process)
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            timed_out = _snapshot(started, process)
            if env.get("GITHUB_ACTIONS") == "true":
                timed_out["linux_process_state"] = _linux_timeout_state(process.pid)
            process.kill()
            _record(env, "spawn", started, family, model, process, snapshot=spawned)
            _record(
                env,
                "timeout",
                started,
                family,
                model,
                process,
                error.stdout,
                error.stderr,
                snapshot=timed_out,
            )
            if os.name == "nt":
                error.stdout, error.stderr = process.communicate()
            else:
                process.wait()
            _record(env, "exit", started, family, model, process)
            raise
        except BaseException:
            process.kill()
            _record(env, "spawn", started, family, model, process, snapshot=spawned)
            _record(env, "error", started, family, model, process)
            raise
        status = process.poll()
        _record(env, "spawn", started, family, model, process, snapshot=spawned)
        _record(env, "exit", started, family, model, process, stdout, stderr)
    return subprocess.CompletedProcess(process.args, status, stdout, stderr)
