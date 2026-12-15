"""Read-only native hooks/list probe: installed-tool Python SCRIPT SESSION_ID."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from itertools import islice
from pathlib import Path
from uuid import UUID

from ucode.os_compatibility import subprocess_cross_os

LIMIT = 1_048_576


def hook_report(result, command):
    entries = result.get("data", [])
    owned = []
    for entry in entries:
        for hook in entry.get("hooks", []):
            if hook.get("handlerType") != "command" or hook.get("command") != command:
                continue
            owned.append(
                {
                    key: hook.get(key)
                    for key in ("eventName", "matcher", "enabled", "trustStatus", "isManaged")
                }
            )
    return {
        "view": "fresh native config discovery, not the running Desktop thread snapshot",
        "owned_handlers": owned,
        "owned_handler_found": bool(owned),
        "discovery_warning_count": sum(len(e.get("warnings", [])) for e in entries),
        "discovery_error_count": sum(len(e.get("errors", [])) for e in entries),
    }


def query(binary, home, cwd):
    messages = queue.Queue(maxsize=101)
    process = subprocess_cross_os.popen(
        [str(binary), "app-server", "--listen", "stdio://"],
        cwd=cwd,
        env={**os.environ, "CODEX_HOME": str(home)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    stdin, stdout = process.stdin, process.stdout
    assert stdin is not None and stdout is not None

    def read():
        for _ in range(100):
            line = stdout.readline(LIMIT + 1)
            if not line or len(line) > LIMIT:
                break
            try:
                messages.put_nowait(json.loads(line))
            except ValueError:
                continue
        messages.put_nowait({"probe_eof": True})

    reader = threading.Thread(target=read, daemon=True)
    reader.start()

    def send(message):
        stdin.write(json.dumps(message) + "\n")
        stdin.flush()

    def response(request_id):
        deadline = time.monotonic() + 10
        for _ in range(100):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("native_rpc_timeout")
            message = messages.get(timeout=remaining)
            if message.get("probe_eof"):
                raise RuntimeError("native_rpc_eof")
            if message.get("id") == request_id:
                if "error" in message:
                    return {"rpc_error_code": message["error"].get("code")}
                return message["result"]
        raise RuntimeError("native_rpc_response_limit")

    try:
        send(
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "ug_hook_admission_probe", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                },
            }
        )
        initialized = response(1)
        if "rpc_error_code" in initialized:
            return initialized
        send({"method": "initialized"})
        send({"id": 2, "method": "hooks/list", "params": {"cwds": [str(cwd)]}})
        return response(2)
    finally:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
        reader.join(timeout=1)
        stdin.close()
        stdout.close()


def main():
    session_id = str(UUID(sys.argv[1]))
    home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).resolve()
    record_path = Path.home() / ".ucode/codex-desktop-routing.json"
    record = json.loads(record_path.read_text())
    if record.get("home") != str(home):
        raise RuntimeError("routing_home_mismatch")
    paths = list(islice(home.glob(f"sessions/*/*/*/*{session_id}.jsonl"), 2))
    if len(paths) != 1:
        raise RuntimeError("parent_session_not_unique_or_missing")
    with paths[0].open("rb") as source:
        row = json.loads(source.readline(LIMIT + 1))
    metadata = row.get("payload", {})
    if (
        row.get("type") != "session_meta"
        or metadata.get("id") != session_id
        or metadata.get("originator") != "Codex Desktop"
        or (isinstance(metadata.get("source"), dict) and "subagent" in metadata["source"])
    ):
        raise RuntimeError("not_requested_desktop_parent")
    cwd = Path(metadata["cwd"])
    if not cwd.is_absolute() or not cwd.is_dir():
        raise RuntimeError("parent_cwd_unavailable")
    command = record["group"]["hooks"][0]["command"]
    binary = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
    if not binary.is_file():
        raise RuntimeError("native_app_binary_missing")
    result = query(binary, home, cwd)
    print(
        json.dumps(
            {
                "session_id": session_id,
                **(result if "rpc_error_code" in result else hook_report(result, command)),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(
            json.dumps(
                {
                    "probe_error_type": type(exc).__name__,
                    "known_reason": str(exc) if isinstance(exc, RuntimeError) else None,
                }
            )
        )
        sys.exit(1)
