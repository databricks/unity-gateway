"""Let native Codex trust only the exact installed UG hook."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
from contextlib import contextmanager

from ucode.agents import codex
from ucode.agents.desktop import codex_routing as routing
from ucode.os_compatibility import subprocess_cross_os
from ucode.ui import print_note, print_warning

MANUAL_APPROVAL_GUIDANCE = (
    "Automatic approval failed. Desktop routing is not active until the hook is trusted. "
    "In Desktop Settings > Hooks, approve only Unity Gateway's PreToolUse handler."
)


@contextmanager
def _native_client():
    process = subprocess_cross_os.popen(
        [codex.SPEC["binary"], "app-server", "--stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        cwd=routing.hooks_path().parent,
    )
    input_stream, output_stream = process.stdin, process.stdout
    assert input_stream is not None and output_stream is not None
    readers = []
    try:

        def request(method, params):
            input_stream.write(
                json.dumps({"id": method, "method": method, "params": params}) + "\n"
            )
            input_stream.flush()
            responses = queue.Queue(maxsize=1)

            def read_response():
                try:
                    for _ in range(100):
                        line = output_stream.readline(1_048_577)
                        if not line or len(line) > 1_048_576:
                            break
                        response = json.loads(line)
                        if not isinstance(response, dict):
                            break
                        if response.get("id") == method:
                            responses.put(response)
                            return
                except (OSError, ValueError):
                    pass
                responses.put({"error": "Native hook approval response unavailable"})

            reader = threading.Thread(target=read_response, daemon=True)
            readers.append(reader)
            reader.start()
            try:
                response = responses.get(timeout=10)
            except queue.Empty:
                raise RuntimeError("Native hook approval timed out") from None
            if "error" in response:
                raise RuntimeError("Native Codex does not support this hook approval request")
            return response["result"]

        request(
            "initialize",
            {
                "clientInfo": {"name": "unity_gateway", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        input_stream.write('{"method":"initialized","params":{}}\n')
        input_stream.flush()
        yield request
    finally:
        try:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        finally:
            input_stream.close()
            for reader in readers:
                reader.join(timeout=1)
            if not any(reader.is_alive() for reader in readers):
                output_stream.close()


def _reviewable_hook(request, group):
    entries = request("hooks/list", {"cwds": [str(routing.hooks_path().parent)]})["data"]
    if not isinstance(entries, list):
        raise RuntimeError("Invalid native hook inventory")
    hooks = [
        hook
        for entry in entries
        if isinstance(entry, dict) and not entry.get("errors")
        for hook in entry.get("hooks", [])
        if isinstance(hook, dict)
        and (
            hook.get("source") == "user"
            and hook.get("sourcePath") == str(routing.hooks_path())
            and hook.get("eventName") == "preToolUse"
            and hook.get("handlerType") == "command"
            and hook.get("matcher") == group["matcher"]
            and hook.get("command") == routing.hook_command(group)
            and hook.get("enabled") is True
            and hook.get("isManaged") is False
            and hook.get("trustStatus") in {"trusted", "untrusted", "modified"}
            and isinstance(hook.get("key"), str)
            and hook["key"]
            and isinstance(hook.get("currentHash"), str)
            and hook["currentHash"]
        )
    ]
    if len(hooks) != 1:
        raise RuntimeError("Native Codex did not identify exactly one enabled UG handler")
    return hooks[0]


def approve_hook() -> bool:
    """Return true only when native Codex confirms the exact installed handler is trusted."""
    try:
        group = routing.installed_group()
        if group is None:
            return False
        binding = routing._owned_binding(group)
        if (
            not binding
            or binding.get("managed")
            or binding["python"] != os.path.abspath(sys.executable)
        ):
            return False
        with _native_client() as request:
            hook = _reviewable_hook(request, group)
            if routing.installed_group() != group:
                raise RuntimeError("UG hook changed during approval; run on again")
            if hook["trustStatus"] == "trusted":
                return True
            if routing.installed_group() != group or _reviewable_hook(request, group) != hook:
                raise RuntimeError("UG hook changed during approval; run on again")
            result = request(
                "config/value/write",
                {
                    "keyPath": "hooks.state",
                    "value": {hook["key"]: {"trusted_hash": hook["currentHash"]}},
                    "mergeStrategy": "upsert",
                    "filePath": str(routing.hooks_path().parent / "config.toml"),
                },
            )
            verified = _reviewable_hook(request, group)
            if (
                result.get("status") != "ok"
                or routing.installed_group() != group
                or verified["currentHash"] != hook["currentHash"]
                or verified["key"] != hook["key"]
                or verified["trustStatus"] != "trusted"
            ):
                raise RuntimeError("Native Codex could not confirm hook approval")
            print_note("UG handler approved by native Codex.")
            return True
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.TimeoutExpired,
    ) as exc:
        print_warning(f"Could not approve the UG hook through native Codex: {exc}")
        return False
