"""Check a Desktop connector's MCP initialization in two launch environments."""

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
backend_observer = runpy.run_path(str(Path(__file__).parent / "mcp-backend-observer.py"))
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
                if type(message.get("id")) is not int or message["id"] != INITIALIZE["id"]:
                    continue
                if "error" in message:
                    result.put("rpc_error")
                    return
                payload = message.get("result")
                info = payload.get("serverInfo") if isinstance(payload, dict) else None
                if (
                    isinstance(payload, dict)
                    and isinstance(payload.get("protocolVersion"), str)
                    and isinstance(payload.get("capabilities"), dict)
                    and isinstance(info, dict)
                    and isinstance(info.get("name"), str)
                    and isinstance(info.get("version"), str)
                ):
                    result.put("initialized")
                else:
                    result.put("invalid_response")
                return
        result.put("invalid_response" if pending else "eof")
    except OSError:
        result.put("read_error")


def check(server, environment, *, timeout=45):
    command = [server["command"], *server.get("args", [])]
    env = {**environment, **(server.get("env") or {})}
    child = None
    reader = None
    status = "eof"
    backend = {"status": "unavailable"}
    shutdown = "graceful"
    stopping = False
    try:
        with defer_stop_signals():
            child = process.popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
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
            if status == "initialized":
                backend = backend_observer["connected_backends"](child.pid, env.get("HOME", ""))
        except (BrokenPipeError, OSError):
            status = "eof"
    except BaseException:
        stopping = True
        raise
    finally:
        if child is not None:
            with defer_stop_signals():
                if child.stdin is not None:
                    try:
                        child.stdin.close()
                    except OSError:
                        pass
                if stopping:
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
                        child.kill()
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
        "backend": backend,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--server", required=True)
    parser.add_argument("--desktop-warmup", action="store_true")
    args = parser.parse_args()
    try:
        profile = json.loads(args.profile.read_text(encoding="utf-8-sig"))
        server = next(s for s in profile["managedMcpServers"] if s.get("name") == args.server)
        minimal = {key: os.environ[key] for key in DEFAULT_KEYS if key in os.environ}
        if args.desktop_warmup:
            derive_path = runpy.run_path(str(Path(__file__).parent / "macos/warmup-path.py"))[
                "desktop_warmup_path"
            ]
            path, path_status = derive_path(dict(os.environ))
            report = {"pathStatus": path_status}
            if path is not None:
                minimal["PATH"] = path
                report["defaultEnvironment"] = check(server, minimal)
        else:
            report = {
                "fullEnvironment": check(server, dict(os.environ)),
                "defaultEnvironment": check(server, minimal),
            }
    except (OSError, ValueError, KeyError, StopIteration, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "unavailable", "errorType": type(exc).__name__}))
        return 1
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop_check)
    try:
        sys.exit(main())
    except CheckStopped:
        sys.exit(143)
