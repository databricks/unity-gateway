"""Let native Codex trust only the exact installed UG hook."""

from __future__ import annotations

import json
import queue
import re
import subprocess
import threading
from contextlib import contextmanager, suppress
from pathlib import Path

from ucode.agents import codex
from ucode.os_compatibility import subprocess_cross_os
from ucode.ui import print_warning_err

MANUAL_APPROVAL_GUIDANCE = (
    "Codex could not confirm automatic hook approval. Check Unity Gateway's PreToolUse "
    "handler in Desktop Settings > Hooks and retry ug chatgpt-desktop-smart-routing on."
)
_PRE_TOOL_USE_KEY_RE = re.compile(r"^([0-9]+):([0-9]+)$")
_NATIVE_CLIENT_ERRORS = (
    OSError,
    RuntimeError,
    ValueError,
    KeyError,
    TypeError,
    subprocess.TimeoutExpired,
)


@contextmanager
def _native_client(home, native_cli: Path | None = None):
    binary = str(native_cli) if native_cli is not None else codex.SPEC["binary"]
    process = subprocess_cross_os.popen(
        [binary, "app-server", "--stdio"],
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


def _user_pre_tool_use_hooks(request, path) -> list[dict]:
    entries = request("hooks/list", {"cwds": [str(path.parent)]})["data"]
    if not isinstance(entries, list):
        raise RuntimeError("Invalid native hook inventory")
    return [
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
            and isinstance(hook.get("enabled"), bool)
            and hook.get("isManaged") is False
            and hook.get("trustStatus") in {"trusted", "untrusted", "modified"}
            and isinstance(hook.get("key"), str)
            and hook["key"]
            and isinstance(hook.get("currentHash"), str)
            and hook["currentHash"]
        )
    ]


def _reviewable_hook(request, path, matcher, command):
    hooks = [
        hook
        for hook in _user_pre_tool_use_hooks(request, path)
        if hook.get("matcher") == matcher
        and hook.get("command") == command
        and hook.get("enabled") is True
    ]
    if len(hooks) != 1:
        raise RuntimeError("Native Codex did not identify exactly one enabled UG handler")
    return hooks[0]


def approve(path, matcher: str, command: str, *, native_cli: Path | None = None) -> None:
    """Trust only the handler identified by Codex for this installation."""
    try:
        client = (
            _native_client(path.parent)
            if native_cli is None
            else _native_client(path.parent, native_cli)
        )
        with client as request:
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
    except _NATIVE_CLIENT_ERRORS as exc:
        raise RuntimeError(MANUAL_APPROVAL_GUIDANCE) from exc


def _read_user_hook_state(request, config_path) -> tuple[dict, str]:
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
    return state, layer["version"]


def _user_hook_state(request, config_path, key):
    state, version = _read_user_hook_state(request, config_path)
    if key not in state:
        return None
    remaining = {name: value for name, value in state.items() if name != key}
    return remaining, version


def _parse_pre_tool_use_key(key: str, prefix: str) -> tuple[int, int] | None:
    if not key.startswith(prefix):
        return None
    match = _PRE_TOOL_USE_KEY_RE.match(key[len(prefix) :])
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _obsolete_hook_keys(
    before_hooks: list[dict], obsolete: list[tuple[int, str, str]]
) -> dict[tuple[int, str, str], str]:
    matched: dict[tuple[int, str, str], str] = {}
    for entry in obsolete:
        group_index, matcher, command = entry
        candidates = [
            hook
            for hook in before_hooks
            if hook.get("matcher") == matcher and hook.get("command") == command
        ]
        # A same-command hook at another index is not UG's and must keep its trust record.
        suffix = f":pre_tool_use:{group_index}:0"
        candidates = [hook for hook in candidates if hook["key"].endswith(suffix)]
        if len(candidates) != 1:
            raise RuntimeError("Native Codex did not identify exactly one obsolete UG handler")
        matched[entry] = candidates[0]["key"]
    return matched


def _expected_shifted_hooks(
    before_hooks: list[dict], prefix: str, shifted_groups: dict[int, int]
) -> dict[str, tuple[str, str, bool]]:
    expected: dict[str, tuple[str, str, bool]] = {}
    for hook in before_hooks:
        parsed = _parse_pre_tool_use_key(hook["key"], prefix)
        if parsed is None:
            # Unrecognized keys would leave shifted records on their old positions unchecked.
            raise RuntimeError("Native Codex returned an unrecognized hook key")
        old_group_index, hook_index = parsed
        if old_group_index in shifted_groups:
            new_key = f"{prefix}{shifted_groups[old_group_index]}:{hook_index}"
            expected[new_key] = (hook["currentHash"], hook["trustStatus"], hook["enabled"])
    return expected


def _rewrite_pre_tool_use_state(
    state: dict,
    *,
    prefix: str,
    obsolete_keys: set[str],
    obsolete_indices: set[int],
    shifted_groups: dict[int, int],
) -> dict:
    updated: dict = {}
    for key, value in state.items():
        if key in obsolete_keys:
            continue
        parsed = _parse_pre_tool_use_key(key, prefix)
        if parsed is None:
            updated[key] = value
            continue
        old_group_index, hook_index = parsed
        if old_group_index in obsolete_indices:
            continue
        if old_group_index in shifted_groups:
            new_key = f"{prefix}{shifted_groups[old_group_index]}:{hook_index}"
            updated[new_key] = value
        else:
            updated[key] = value
    return updated


def _rollback_hook_state(
    request,
    config_path,
    old_state: dict,
    new_state: dict,
    written_version,
    write_exc: BaseException,
) -> None:
    try:
        if not isinstance(written_version, str):
            # A versionless replace could overwrite concurrent Desktop trust edits.
            current_state, written_version = _read_user_hook_state(request, config_path)
            if current_state != new_state:
                raise RuntimeError("Codex hook trust state changed after UG's write")
        result = request(
            "config/value/write",
            {
                "keyPath": "hooks.state",
                "value": old_state,
                "mergeStrategy": "replace",
                "filePath": str(config_path),
                "expectedVersion": written_version,
            },
        )
        if not isinstance(result, dict) or result.get("status") != "ok":
            raise RuntimeError("Codex did not confirm hook state rollback")
    except _NATIVE_CLIENT_ERRORS as rollback_exc:
        raise RuntimeError(
            "Could not update hooks.json or restore Codex hook trust state "
            f"({rollback_exc}). Recheck Desktop Settings > Hooks because hook trust or "
            "disabled flags may now apply to a different hook."
        ) from write_exc


def _verify_reconciled_hooks(
    request,
    path,
    *,
    obsolete_keys: dict[tuple[int, str, str], str],
    expected_shifted: dict[str, tuple[str, str, bool]],
) -> None:
    after_hooks = _user_pre_tool_use_hooks(request, path)
    after_by_key = {hook["key"]: hook for hook in after_hooks}

    for new_key, (expected_hash, expected_status, expected_enabled) in expected_shifted.items():
        hook = after_by_key.get(new_key)
        if (
            hook is None
            or hook["currentHash"] != expected_hash
            or hook["trustStatus"] != expected_status
            or hook["enabled"] is not expected_enabled
        ):
            raise RuntimeError("Codex did not confirm shifted hook trust state")

    for entry, old_key in obsolete_keys.items():
        if old_key in expected_shifted:
            continue
        _, matcher, command = entry
        hook = after_by_key.get(old_key)
        if hook is None:
            continue
        if (hook.get("matcher") == matcher and hook.get("command") == command) or hook[
            "trustStatus"
        ] == "trusted":
            raise RuntimeError("Codex did not confirm hook approval cleanup")


class HookTrustStateUnknownError(RuntimeError):
    """Codex may have applied a hooks.state write that hooks.json does not match."""


def _version_if_write_applied(request, config_path, old_state, new_state, write_exc) -> str:
    # Codex can apply the write and then lose its reply (timeout, closed pipe).
    unknown = HookTrustStateUnknownError(
        "Codex may have updated hook trust state without confirming it, and hooks.json is "
        "unchanged. Recheck Desktop Settings > Hooks because hook trust or disabled flags may "
        "now apply to a different hook."
    )
    try:
        state, version = _read_user_hook_state(request, config_path)
    except _NATIVE_CLIENT_ERRORS as read_exc:
        raise unknown from read_exc
    if state == new_state:
        return version
    if state == old_state:
        raise write_exc
    raise unknown from write_exc


@contextmanager
def reconcile_pre_tool_use(
    path,
    obsolete: list[tuple[int, str, str]],
    shifted_groups: dict[int, int],
    *,
    native_cli: Path | None = None,
):
    """Drop obsolete UG trust records and re-key shifted PreToolUse records around a hooks write."""
    body_failed = False
    verifying = False
    try:
        client = (
            _native_client(path.parent)
            if native_cli is None
            else _native_client(path.parent, native_cli)
        )
        with client as request:
            before_hooks = _user_pre_tool_use_hooks(request, path)
            prefix = f"{path}:pre_tool_use:"
            obsolete_keys = _obsolete_hook_keys(before_hooks, obsolete)
            obsolete_indices = {group_index for group_index, _, _ in obsolete}
            expected_shifted = _expected_shifted_hooks(before_hooks, prefix, shifted_groups)
            config_path = path.parent / "config.toml"
            old_state, version = _read_user_hook_state(request, config_path)
            new_state = _rewrite_pre_tool_use_state(
                old_state,
                prefix=prefix,
                obsolete_keys=set(obsolete_keys.values()),
                obsolete_indices=obsolete_indices,
                shifted_groups=shifted_groups,
            )
            wrote_state = False
            written_version = None
            if new_state != old_state:
                try:
                    result = request(
                        "config/value/write",
                        {
                            "keyPath": "hooks.state",
                            "value": new_state,
                            "mergeStrategy": "replace",
                            "filePath": str(config_path),
                            "expectedVersion": version,
                        },
                    )
                    if not isinstance(result, dict) or result.get("status") != "ok":
                        raise RuntimeError("Codex did not confirm hook approval cleanup")
                except _NATIVE_CLIENT_ERRORS as write_exc:
                    # An unconfirmed reply does not mean Codex left hooks.state unchanged.
                    applied_version = _version_if_write_applied(
                        request, config_path, old_state, new_state, write_exc
                    )
                    result = {"status": "ok", "version": applied_version}
                wrote_state = True
                written_version = result.get("version")
            try:
                yield
            except BaseException as write_exc:
                body_failed = True
                if wrote_state:
                    try:
                        _rollback_hook_state(
                            request, config_path, old_state, new_state, written_version, write_exc
                        )
                    except RuntimeError as rollback_exc:
                        if isinstance(write_exc, Exception):
                            raise
                        # Keep Ctrl-C and SystemExit visible; only report the failed rollback.
                        print_warning_err(str(rollback_exc))
                raise
            verifying = True
            _verify_reconciled_hooks(
                request,
                path,
                obsolete_keys=obsolete_keys,
                expected_shifted=expected_shifted,
            )
    except _NATIVE_CLIENT_ERRORS as exc:
        if body_failed or isinstance(exc, HookTrustStateUnknownError):
            raise
        if verifying:
            # Both files are already written and consistent, so failing would only hide that.
            print_warning_err(
                "Updated Codex hooks and trust state, but Codex could not confirm the final "
                f"hook approval state ({exc}). Check Desktop Settings > Hooks."
            )
            return
        raise RuntimeError(
            "Codex could not remove the UG hook's trust record. Check Desktop Settings > Hooks."
        ) from exc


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
                not isinstance(result, dict)
                or result.get("status") != "ok"
                or verified["key"] != hook["key"]
                or verified["trustStatus"] == "trusted"
            ):
                raise RuntimeError("Codex did not confirm hook approval cleanup")
    except _NATIVE_CLIENT_ERRORS as exc:
        raise RuntimeError(
            "Codex could not remove the UG hook's trust record. Check Desktop Settings > Hooks."
        ) from exc
