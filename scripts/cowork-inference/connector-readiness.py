"""Wait for the current Desktop launch to connect its managed web-search connector."""

import base64
import hashlib
import json
import os
import runpy
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ucode.os_compatibility import subprocess_cross_os as process

_diagnostics = runpy.run_path(str(Path(__file__).parent / "macos/diagnostics.py"))
redact = _diagnostics["redact"]
defer_stop_signals = runpy.run_path(str(Path(__file__).parent / "signal-cleanup.py"))[
    "defer_stop_signals"
]
login_shell_path = runpy.run_path(str(Path(__file__).parent / "mcp-identity-diagnostics.py"))[
    "login_shell_path"
]


class ConnectorTimeout(RuntimeError):
    pass


def log_checkpoint(log):
    try:
        data = log.read_bytes()
    except FileNotFoundError:
        return 0, ""
    return len(data), base64.b64encode(hashlib.sha256(data).digest()).decode()


def warm_shared_backend(evidence, profile_path, server_name):
    """Warm the shared backend before each Desktop launch attempt; failures are
    evidence-only (see tests/failure_log/2026-12-12-cowork-mcp-connector-cold-start.md)."""
    deadline = time.monotonic() + 150
    record: dict[str, Any]
    try:
        candidate, path_status = login_shell_path(os.environ)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if type(exc).__name__ == "ProbeStopped":
            raise
        candidate, path_status = None, {"status": "unavailable", "reason": "cleanup_failed"}
    try:
        child = process.popen(
            [
                sys.executable,
                str(Path(__file__).parent / "mcp-connect-check.py"),
                "--profile",
                str(profile_path),
                "--server",
                server_name,
                "--warmup-stdin",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            stdin=subprocess.PIPE,
        )
        try:
            stdout, _ = child.communicate(
                input=json.dumps({"path": candidate}), timeout=max(0, deadline - time.monotonic())
            )
        except BaseException:
            with defer_stop_signals():
                try:
                    child.terminate()
                except ProcessLookupError:
                    pass
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    try:
                        child.kill()
                    except ProcessLookupError:
                        pass
                    child.wait(timeout=3)
            raise
        record = {"warmup": "returned", "returncode": child.returncode}
        try:
            report = json.loads(stdout or "")
        except ValueError:
            record["reportParsed"] = False
        else:
            if not isinstance(report, dict) or report.get("status") == "unavailable":
                record["reportParsed"] = False
            for environment in ("fullEnvironment", "defaultEnvironment"):
                variant = report.get(environment) if isinstance(report, dict) else None
                if isinstance(variant, dict) and isinstance(
                    variant.get("returncode"), (int, type(None))
                ):
                    record[environment] = {
                        "initialized": bool(variant.get("initialized")),
                        "returncode": variant["returncode"],
                        "status": variant.get("status"),
                        "shutdown": variant.get("shutdown"),
                        "backend": variant.get("backend"),
                        **(
                            {"pathSource": variant["pathSource"]} if "pathSource" in variant else {}
                        ),
                    }
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if type(exc).__name__ == "ProbeStopped":
            # The probe was cancelled; match by name because this script holds a
            # different runpy copy of the class than the signal handler raises.
            raise
        record = {"warmup": "unavailable", "errorType": type(exc).__name__}
    record["loginShellPath"] = path_status
    try:
        (Path(evidence) / "mcp-warmup.json").write_text(json.dumps(record), encoding="utf-8")
    except OSError as exc:
        if type(exc).__name__ == "ProbeStopped":
            raise
        # Evidence-only: a broken evidence dir must not fail the Desktop launch.
    return record, candidate


def wait_for_connector(log, offset, prefix_hash, deadline):
    # Desktop parks a failed connect and retries it lazily (observed in a passing run:
    # connect failed at 22:07:10, lazy reconnect, connected again at 22:09:01), so a
    # failure line must not end the wait; only the deadline can.
    if not log.exists() and not offset and not prefix_hash:
        # An empty checkpoint means the log was already absent before the launch; Desktop
        # logs startup well before its window opens, so it will never appear at this path.
        raise RuntimeError(
            f"Desktop log not found at {log}; cannot observe the web_search connector"
        )
    last_failure = ""
    while time.monotonic() < deadline:
        try:
            data = log.read_bytes()
        except FileNotFoundError:
            data = b""
        if len(data) < offset or (
            prefix_hash
            and base64.b64encode(hashlib.sha256(data[:offset]).digest()).decode() != prefix_hash
        ):
            offset = 0
        for line in data[offset:].decode("utf-8", errors="replace").splitlines():
            if "[custom3p-mcp]" not in line or "name: 'web_search'" not in line:
                continue
            if "connect failed" in line:
                last_failure = redact(line)
            elif "connected {" in line:
                print(redact(line), flush=True)
                return
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    message = "web_search connector did not connect within the task deadline"
    if last_failure:
        message += "; last connector failure: " + last_failure
    raise ConnectorTimeout(message)


if __name__ == "__main__":
    try:
        wait_for_connector(
            Path(sys.argv[1]),
            int(sys.argv[2]),
            # PowerShell drops empty native arguments, so the CLI maps a '-' sentinel
            # to the empty prefix hash that Get-CoworkLogCheckpoint returns for a
            # missing log.
            "" if sys.argv[3] == "-" else sys.argv[3],
            time.monotonic() + float(sys.argv[4]),
        )
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
