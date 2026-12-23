"""Let native Codex trust only the exact installed UG hook."""

from __future__ import annotations

import json
import queue
import subprocess
import threading
from contextlib import contextmanager, suppress

from ucode.agents import codex
from ucode.os_compatibility import subprocess_cross_os

MANUAL_APPROVAL_GUIDANCE = (
    "Codex could not confirm automatic hook approval. Check Unity Gateway's PreToolUse "
    "handler in Desktop Settings > Hooks and retry ug chatgpt-desktop-smart-routing on."
)


@contextmanager
def _native_client(home):
    process = subprocess_cross_os.popen(
        [codex.SPEC["binary"], "app-server", "--stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        cwd=home,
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

        initialized = request(
            "initialize",
            {
                "clientInfo": {"name": "unity_gateway", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        if initialized.get("codexHome") != str(home):
            raise RuntimeError("Codex is using a different home directory.")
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
            # After a broken pipe the unflushed request is still buffered, so close() raises
            # again; stdout must still be closed.
            with suppress(OSError):
                input_stream.close()
            for reader in readers:
                reader.join(timeout=1)
            if not any(reader.is_alive() for reader in readers):
                output_stream.close()


def _reviewable_hook(request, path, matcher, command):
    entries = request("hooks/list", {"cwds": [str(path.parent)]})["data"]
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
            and hook.get("sourcePath") == str(path)
            and hook.get("eventName") == "preToolUse"
            and hook.get("handlerType") == "command"
            and hook.get("matcher") == matcher
            and hook.get("command") == command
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


def approve(path, matcher: str, command: str) -> None:
    """Trust only the handler identified by Codex for this installation."""
    try:
        with _native_client(path.parent) as request:
            hook = _reviewable_hook(request, path, matcher, command)
            if hook["trustStatus"] == "trusted":
                return
            key, digest = hook["key"], hook["currentHash"]
            result = request(
                "config/value/write",
                {
                    "keyPath": "hooks.state",
                    "value": {key: {"trusted_hash": digest}},
                    "mergeStrategy": "upsert",
                    "filePath": str(path.parent / "config.toml"),
                },
            )
            verified = _reviewable_hook(request, path, matcher, command)
            if (
                result.get("status") != "ok"
                or verified["key"] != key
                or verified["currentHash"] != digest
                or verified["trustStatus"] != "trusted"
            ):
                raise RuntimeError("Codex did not confirm hook approval")
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.TimeoutExpired,
    ) as exc:
        raise RuntimeError(MANUAL_APPROVAL_GUIDANCE) from exc


def _user_hook_state(request, config_path, key):
    response = request("config/read", {"includeLayers": True})
    layers = response.get("layers") if isinstance(response, dict) else None
    if not isinstance(layers, list):
        raise RuntimeError("Codex did not return configuration layers")
    user_layers = [
        layer
        for layer in layers
        if isinstance(layer, dict)
        and isinstance(layer.get("name"), dict)
        and layer["name"].get("type") == "user"
        and layer["name"].get("file") == str(config_path)
    ]
    if len(user_layers) != 1:
        raise RuntimeError("Codex did not identify the user configuration layer")
    layer = user_layers[0]
    config = layer.get("config")
    hooks = config.get("hooks", {}) if isinstance(config, dict) else None
    state = hooks.get("state", {}) if isinstance(hooks, dict) else None
    if not isinstance(state, dict) or not isinstance(layer.get("version"), str):
        raise RuntimeError("Codex did not return the UG hook trust record")
    if key not in state:
        return None
    remaining = {name: value for name, value in state.items() if name != key}
    return remaining, layer["version"]


def forget(path, matcher: str, command: str) -> None:
    """Remove only the native trust record Codex assigned to this UG hook."""
    try:
        with _native_client(path.parent) as request:
            hook = _reviewable_hook(request, path, matcher, command)
            config_path = path.parent / "config.toml"
            record = _user_hook_state(request, config_path, hook["key"])
            if record is None:
                return
            state, version = record
            result = request(
                "config/value/write",
                {
                    "keyPath": "hooks.state",
                    "value": state,
                    "mergeStrategy": "replace",
                    "filePath": str(config_path),
                    "expectedVersion": version,
                },
            )
            verified = _reviewable_hook(request, path, matcher, command)
            if (
                result.get("status") != "ok"
                or verified["key"] != hook["key"]
                or verified["trustStatus"] == "trusted"
            ):
                raise RuntimeError("Codex did not confirm hook approval cleanup")
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.TimeoutExpired,
    ) as exc:
        raise RuntimeError(
            "Codex could not remove the UG hook's trust record. Check Desktop Settings > Hooks."
        ) from exc
