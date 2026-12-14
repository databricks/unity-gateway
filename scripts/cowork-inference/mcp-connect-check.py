"""Diagnose a Desktop MCP connector by starting its command the way Desktop would.

Runs the connector from Desktop's profile twice, with the full job environment and with only
the basic system variables an MCP client passes by default, and reports whether each answers an
MCP `initialize` request. Prints a JSON report; it never fails the task by itself.
"""

import argparse
import json
import os
import queue
import runpy
import signal
import subprocess
import sys
import threading
from pathlib import Path

from ucode.os_compatibility import subprocess_cross_os as process

# The MCP SDK's default stdio environment, which desktop MCP clients start servers with.
DEFAULT_KEYS = (
    ("APPDATA", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "PATH", "PROCESSOR_ARCHITECTURE")
    + ("SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "USERNAME", "USERPROFILE", "PROGRAMFILES")
    if os.name == "nt"
    else ("HOME", "LOGNAME", "PATH", "SHELL", "TERM", "USER")
)
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "cowork-ci-check", "version": "1"},
    },
}
MAX_RESPONSE_BYTES = 256 * 1024
defer_stop_signals = runpy.run_path(str(Path(__file__).parent / "signal-cleanup.py"))[
    "defer_stop_signals"
]


class CheckStopped(Exception):
    pass


def stop_check(_signum, _frame):
    raise CheckStopped


def read_initialize_response(stream, result):
    pending = b""
    total = 0
    try:
        while chunk := os.read(stream.fileno(), 4096):
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                result.put("response_too_large")
                return
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                try:
                    message = json.loads(line)
                except (ValueError, RecursionError):
                    result.put("invalid_response")
                    return
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    result.put("invalid_response")
                    return
                if message.get("id") != INITIALIZE["id"]:
                    continue
                if "error" in message:
                    result.put("rpc_error")
                    return
                payload = message.get("result")
                server_info = payload.get("serverInfo") if isinstance(payload, dict) else None
                result.put(
                    "initialized"
                    if (
                        isinstance(payload, dict)
                        and isinstance(payload.get("protocolVersion"), str)
                        and isinstance(payload.get("capabilities"), dict)
                        and isinstance(server_info, dict)
                        and isinstance(server_info.get("name"), str)
                        and isinstance(server_info.get("version"), str)
                    )
                    else "invalid_response"
                )
                return
        result.put("invalid_response" if pending else "eof")
    except OSError:
        result.put("read_error")


def check(server, environment, *, timeout=45):
    command = [server["command"], *server.get("args", [])]
    child = None
    reader = None
    status = "eof"
    shutdown = "graceful"
    interrupted = False
    try:
        with defer_stop_signals():
            child = process.popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={**environment, **(server.get("env") or {})},
            )
        assert child.stdin is not None and child.stdout is not None
        result = queue.Queue(maxsize=1)
        reader = threading.Thread(
            target=read_initialize_response, args=(child.stdout, result), daemon=True
        )
        reader.start()
        try:
            child.stdin.write((json.dumps(INITIALIZE) + "\n").encode())
            child.stdin.flush()
            try:
                status = result.get(timeout=timeout)
            except queue.Empty:
                status = "timeout"
        except (BrokenPipeError, OSError):
            status = "eof"
    except BaseException:
        interrupted = True
        raise
    finally:
        if child is not None:
            with defer_stop_signals():
                if child.stdin is not None:
                    try:
                        child.stdin.close()
                    except OSError:
                        pass
                if interrupted:
                    try:
                        child.terminate()
                    except ProcessLookupError:
                        pass
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    shutdown = "terminated"
                    try:
                        child.terminate()
                    except ProcessLookupError:
                        pass
                    try:
                        child.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        shutdown = "killed"
                        try:
                            child.kill()
                        except ProcessLookupError:
                            pass
                        child.wait(timeout=2)
                if reader is not None and reader.ident is not None:
                    reader.join(timeout=1)
                if child.stdout is not None:
                    child.stdout.close()
    if status in {"initialized", "eof"} and shutdown == "graceful" and child.returncode != 0:
        status = "nonzero_exit"
    return {
        "initialized": status == "initialized",
        "status": status,
        "returncode": child.returncode,
        "shutdown": shutdown,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--server", required=True)
    args = parser.parse_args()
    profile = json.loads(args.profile.read_text(encoding="utf-8-sig"))
    server = next(s for s in profile["managedMcpServers"] if s.get("name") == args.server)
    minimal = {key: os.environ[key] for key in DEFAULT_KEYS if key in os.environ}
    print(
        json.dumps(
            {
                "command": [server["command"], *server.get("args", [])],
                "configuredEnvKeys": sorted(server.get("env") or {}),
                "fullEnvironment": check(server, dict(os.environ)),
                "defaultEnvironment": check(server, minimal),
            }
        )
    )


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop_check)
    try:
        sys.exit(main())
    except CheckStopped:
        sys.exit(143)
