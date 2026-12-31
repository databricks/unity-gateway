"""Admin-installed Smart Router assets for Claude Code's managed settings directory."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import sys
from pathlib import Path

from ucode import config_io, managed_files
from ucode.agents import claude
from ucode.agents.claude_auto import is_auto_model, model_available
from ucode.agents.desktop import mdm
from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER, MODEL_SERVICE_PARENT_SCHEMA_HEADER
from ucode.env import env_bool
from ucode.os_compatibility import subprocess_cross_os, system_cross_os
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock
from ucode.smart_routing import native_claude as native
from ucode.workspace import SELECTOR_HEADER_NAMES, split_workspace_url

DROP_IN = Path("managed-settings.d/ug-native-smart-router.json")
RECORD = Path("ug-native-smart-router-files.json")
SKILL = Path(".claude/skills/smart-router/SKILL.md")
SESSION_COMMAND = "claude-native-router-session"
_BARE_SESSION_COMMAND = re.compile(rf"(?<![\w./-])ug {SESSION_COMMAND}\b")


def _policy(path: Path) -> tuple[dict, str]:
    """Only a machine policy may supply the target, helper and routing candidates."""
    mdm._check_machine_path(path, required=True)
    doc = claude.read_native_settings(path)
    env = doc.get("env") or {}
    if not isinstance(env, dict) or doc.get("disableAllHooks"):
        raise RuntimeError("Claude's managed settings do not allow Smart Router hooks.")
    helper = doc.get("apiKeyHelper")
    args = shlex.split(helper) if isinstance(helper, str) else []
    if (
        len(args) != 4
        or args[1:3] != ["auth-token", "--host"]
        or Path(args[0]).name not in {"ug", "ucode"}
    ):
        raise RuntimeError(
            "Configure a shared ug auth-token helper without a personal profile first."
        )
    host = split_workspace_url(args[3]).host
    if not host.startswith("https://") or args[3] != host:
        raise RuntimeError("The managed helper must name a single HTTPS workspace host.")
    mdm._shared_path(args[0], "Unity Gateway", executable=True)
    headers = {}
    for line in str(env.get("ANTHROPIC_CUSTOM_HEADERS", "")).splitlines():
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().casefold()] = value.strip()
    workspace_id = headers.get(SELECTOR_HEADER_NAMES[1].casefold())
    picker = doc.get("modelPicker")
    rows = picker.get("options") if isinstance(picker, dict) else None
    if not isinstance(rows, list):
        raise RuntimeError(
            "Configure a managed Claude model picker before enabling machine routing."
        )
    models = list(
        dict.fromkeys(
            model
            for row in rows
            if isinstance(row, dict)
            and isinstance(model := row.get("model"), str)
            and model
            and not is_auto_model(model)
            and model_available(model, doc)
        )
    )
    if not models:
        raise RuntimeError("The managed Claude picker contains no permitted routing targets.")
    state = {
        "workspace": host,
        "workspace_id": workspace_id,
        "provider_services": {"claude": headers.get(MODEL_PROVIDER_SERVICE_HEADER.casefold())},
        "model_locations": {"claude": headers.get(MODEL_SERVICE_PARENT_SCHEMA_HEADER.casefold())},
        native.MODELS_KEY: models,
        native.ENABLED_KEY: True,
        "_native_policy_root": path.parent,
    }
    if not native._workspace_matches(state, env):
        raise RuntimeError(
            "The managed gateway and authentication helper must select the same workspace."
        )
    return state, args[0]


def _drop_in(state: dict, executable: str) -> str:
    argv = [executable, native.HOOK_COMMAND, "--managed", "--host", state["workspace"]]
    if state.get("workspace_id"):
        argv.extend(["--workspace-id", state["workspace_id"]])
    handler = {"type": "command", "command": subprocess_cross_os.shell_command(argv), "timeout": 35}
    return (
        json.dumps(
            {"hooks": {"PreToolUse": [{"matcher": "Agent|Task", "hooks": [handler]}]}}, indent=2
        )
        + "\n"
    )


def active_policy() -> dict | None:
    """Recheck the target and installation on each invocation, including after policy changes."""
    path = claude.managed_settings_path()
    if path is None or sys.platform not in ("darwin", "linux"):
        return None
    hook = path.parent / DROP_IN
    if not hook.is_file():
        return None
    mdm._check_machine_path(hook, required=True)
    state, executable = _policy(path)
    for asset in [
        path.parent / SKILL,
        *(native._agent_path(model, path.parent) for model in state[native.MODELS_KEY]),
    ]:
        mdm._check_machine_path(asset, required=True)
    if hook.read_text(encoding="utf-8") != _drop_in(state, executable):
        return None
    return state


def _artifacts(path: Path) -> dict[Path, str]:
    from ucode.smart_routing.v2 import _canonical_claude_model_id, _routed_claude_agent_slug

    state, executable = _policy(path)
    files = {SKILL: _skill(executable)}
    for model in state[native.MODELS_KEY]:
        agent = Path(".claude/agents") / f"{_routed_claude_agent_slug(model)}.md"
        if agent in files or _canonical_claude_model_id(model) != model:
            raise RuntimeError(f"Cannot represent the managed model exactly: {model}")
        files[agent] = native._agent_text(model)
    files[DROP_IN] = _drop_in(state, executable)
    return files


def _skill(executable: str) -> str:
    """Run session controls with the validated executable, as the hook does, not PATH's ug."""
    command = subprocess_cross_os.shell_command([executable, SESSION_COMMAND])
    text, count = _BARE_SESSION_COMMAND.subn(lambda _: command, native.bundled_skill())
    if not count:
        raise RuntimeError("The bundled Smart Router skill has no session control command.")
    return text


def _read(path: Path) -> str | None:
    mdm._check_machine_path(path)
    return path.read_text(encoding="utf-8") if path.exists() else None


def _write(path: Path, text: str | None) -> None:
    if text is None:
        path.unlink(missing_ok=True)
        return
    missing = [parent for parent in path.parents if not parent.exists()]
    for parent in reversed(missing):
        parent.mkdir()
        parent.chmod(0o755)
    config_io.atomic_write_text(path, text)
    path.chmod(0o644)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _publish(root: Path, files: dict[Path, str]) -> None:
    """Only replace unchanged UG files. Publish the hook last and withdraw it first."""
    raw = _read(root / RECORD)
    record = json.loads(raw) if raw is not None else {}
    if not isinstance(record, dict):
        raise RuntimeError("Invalid managed Smart Router file record.")
    previous = {}
    for key, digest in record.items():
        path = Path(key)
        if path not in {SKILL, DROP_IN} and not (
            path.parent == Path(".claude/agents")
            and path.name.startswith("ucode-route-")
            and path.suffix == ".md"
        ):
            raise RuntimeError("Unexpected managed Smart Router file path.")
        text = _read(root / path)
        if text is not None and _digest(text) != digest:
            if files or path == DROP_IN:
                raise RuntimeError(
                    f"Restore the edited managed Smart Router file first: {root / path}"
                )
            from ucode.ui import print_warning

            print_warning(f"Leaving edited Smart Router file in place: {root / path}")
            continue
        previous[path] = text
    for path in files:
        if path not in previous:
            if _read(root / path) is not None:
                raise RuntimeError(f"Refusing to replace an existing file: {root / path}")
            previous[path] = None
    if not previous and not files:
        return
    previous[RECORD] = raw
    desired = dict(files)
    if files:
        desired[RECORD] = json.dumps(
            {str(path): _digest(text) for path, text in files.items()}, indent=2
        )
    order = [p for p in previous if p not in (RECORD, DROP_IN)]
    order = [*order, RECORD, DROP_IN] if files else [DROP_IN, *order, RECORD]
    applied = []
    try:
        for path in order:
            if previous.get(path) != desired.get(path):
                applied.append(path)
                _write(root / path, desired.get(path))
    except (OSError, RuntimeError) as error:
        failed = []
        for path in reversed(applied):
            try:
                _write(root / path, previous.get(path))
            except (OSError, RuntimeError):
                failed.append(str(root / path))
        if failed:
            raise RuntimeError(
                f"{error}. Could not restore these Smart Router files: {', '.join(failed)}"
            ) from error
        raise


def revert() -> None:
    path = claude.managed_settings_path()
    if (
        path is None
        or sys.platform not in ("darwin", "linux")
        or env_bool(managed_files.SKIP_OS_SETTINGS_ENV)
        or not (path.parent / RECORD).is_file()
    ):
        return
    if not system_cross_os.is_admin():
        from ucode.ui import print_warning

        print_warning(
            "Machine-wide Smart Router for Claude stays on. An administrator removes it with "
            "`ug smart-router disable --global --agents claude`."
        )
        return
    set_enabled(False)


def set_enabled(enabled: bool) -> None:
    path = claude.managed_settings_path()
    if path is None or sys.platform not in ("darwin", "linux"):
        raise RuntimeError("Managed Claude Smart Router currently requires macOS or Linux.")
    if not system_cross_os.is_admin() or env_bool(managed_files.SKIP_OS_SETTINGS_ENV):
        raise RuntimeError("Run as an administrator with OS-managed writes enabled.")
    if config_io.is_dry_run() or managed_files.preserve_sessions():
        raise RuntimeError("Machine-wide Smart Router changes require an explicit writable run.")
    root = path.parent
    if enabled:
        mdm._shared_path(sys.executable, "Python", executable=True)
        mdm._shared_path(__file__, "Unity Gateway")
    mdm._check_machine_path(root, required=True)
    lock = root / ".ug-native-smart-router.lock"
    mdm._check_machine_path(lock)
    with lock.open("a+b") as handle:
        acquire_exclusive_file_lock(handle, timeout=5)
        try:
            _publish(root, _artifacts(path) if enabled else {})
        finally:
            release_file_lock(handle)
