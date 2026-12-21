"""Administrator-provisioned Codex routing hooks, without user hook approvals."""

from __future__ import annotations

import copy
import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, MutableMapping, MutableSequence
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import tomlkit

from ucode import config_io, managed_files
from ucode.os_compatibility import subprocess_cross_os, system_cross_os, windows_machine_paths
from ucode.os_compatibility.file_io_cross_os import replace_file
from ucode.os_compatibility.file_lock_cross_os import (
    acquire_exclusive_file_lock,
    release_file_lock,
)

MODULE = "ucode.smart_routing.codex_admin"
PROTOCOL = 1
MANIFEST_NAME = "ug-routing-hooks.json"
SESSION_NAME = "codex-admin-routing.json"
_EVENTS = {
    "PreToolUse": ("route-subagent", "Agent|.*spawn_agent$"),
    "UserPromptSubmit": ("orchestrate-prompt", None),
    "SessionStart": ("orchestrate-start", "startup|resume|compact"),
    "SessionEnd": ("orchestrate-end", None),
}
_MACOS_ETC_PATH = Path("/etc")
_MACOS_PRIVATE_ETC_PATH = Path("/private/etc")
_MISSING = object()


def policy_path() -> Path:
    if sys.platform == "win32":
        return system_cross_os.windows_program_data_dir() / "OpenAI/Codex/requirements.toml"
    return managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH


def _protected(path: Path, *, required: bool = True) -> None:
    if not path.is_absolute():
        raise RuntimeError(f"Administrator path must be absolute: {path}")
    if sys.platform == "win32":
        windows_machine_paths.reject_links(path)
        candidate = path
        while not candidate.exists() and candidate.parent != candidate:
            candidate = candidate.parent
        if required and not path.exists():
            raise RuntimeError(f"Administrator path is missing: {path}")
        for part in (candidate, *candidate.parents):
            if not windows_machine_paths.is_admin_owned(part):
                raise RuntimeError(f"Path must be administrator-owned and protected: {part}")
        return
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            if part == path and required:
                raise RuntimeError(f"Administrator path is missing: {part}") from None
            continue
        if stat.S_ISLNK(info.st_mode):
            if _is_protected_macos_etc_link(part, info):
                _protected(_MACOS_PRIVATE_ETC_PATH)
                continue
            raise RuntimeError(f"Refusing linked administrator path: {part}")
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise RuntimeError(f"Not a regular administrator path: {part}")
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError(f"Path must be root-owned and not group/world writable: {part}")


def _is_protected_macos_etc_link(path: Path, info: os.stat_result) -> bool:
    if sys.platform != "darwin" or path != _MACOS_ETC_PATH:
        return False
    if info.st_uid != 0 or os.readlink(path) not in ("private/etc", "/private/etc"):
        return False
    return True


def _protected_runtime(path: Path, *, required: bool = True) -> None:
    if sys.platform == "win32":
        _protected(path, required=required)
        return
    for part in (path, *path.parents):
        if part.is_symlink():
            if part.lstat().st_uid != 0:
                raise RuntimeError(f"Runtime link must be root-owned: {part}")
            _protected(part.parent.resolve())
    _protected(path.resolve(), required=required)


def _runtime() -> tuple[str, str]:
    """Validate the isolated installation, including its importable code, before trusting it."""
    python = Path(os.path.abspath(sys.executable))
    # A venv interpreter may be a root-owned link to a protected shared interpreter.
    _protected_runtime(python)
    _protected(Path(sys.prefix))
    _protected(Path(__file__).resolve())
    probe = subprocess_cross_os.run(
        [
            str(python),
            "-I",
            "-c",
            "import json, sys, ucode.smart_routing.codex_admin as m; "
            "print(json.dumps([m.__file__, sys.path]))",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=True,
    )
    module, paths = json.loads(probe.stdout)
    if Path(module).resolve() != Path(__file__).resolve():
        raise RuntimeError("Install this UG release in the shared Python environment first.")
    visited = set()
    for value in paths:
        root = Path(value)
        _protected_runtime(root, required=False)
        if root.is_dir():
            for directory, dirs, files in os.walk(root, followlinks=True):
                resolved = Path(directory).resolve()
                if resolved in visited:
                    dirs.clear()
                    continue
                visited.add(resolved)
                for name in (*dirs, *files):
                    _protected_runtime(Path(directory) / name)
    from ucode import databricks

    for candidate in databricks._iter_databricks_executables():
        _protected_runtime(Path(candidate))
    cli = databricks.databricks_cli_path()
    _protected_runtime(Path(cli))
    return str(python), cli


def _write_public(path: Path, content: str) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            if sys.platform != "win32":
                os.fchmod(handle.fileno(), 0o644)
        replace_file(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def hook_groups(python: str) -> dict[str, list[dict]]:
    result = {}
    for event, (operation, matcher) in _EVENTS.items():
        argv = [python, "-I", "-m", MODULE, operation]
        group = {
            "hooks": [
                {
                    "type": "command",
                    "command": shlex.join(argv),
                    "command_windows": subprocess.list2cmdline(argv),
                    "timeout": 3 if event == "SessionEnd" else 35,
                }
            ]
        }
        if matcher:
            group["matcher"] = matcher
        result[event] = [group]
    argv = [python, "-I", "-m", MODULE, "wait-agent"]
    result["PreToolUse"].append(
        {
            "matcher": r"^(?:multi_agent_v\d+__)?wait_agent$",
            "hooks": [
                {
                    "type": "command",
                    "command": shlex.join(argv),
                    "command_windows": subprocess.list2cmdline(argv),
                    "timeout": 35,
                }
            ],
        }
    )
    return result


def _valid_hook_snapshot(value: object) -> bool:
    return (
        isinstance(value, dict)
        and bool(value)
        and all(
            isinstance(event, str)
            and isinstance(groups, list)
            and all(
                isinstance(group, dict)
                and isinstance(group.get("hooks"), list)
                and bool(group["hooks"])
                and all(
                    isinstance(hook, dict)
                    and hook.get("type") == "command"
                    and isinstance(hook.get("command"), str)
                    for hook in group["hooks"]
                )
                for group in groups
            )
            for event, groups in value.items()
        )
    )


def _manifest() -> dict | None:
    path = policy_path().with_name(MANIFEST_NAME)
    if not path.exists():
        return None
    _protected(path)
    value = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(value, dict)
        or value.get("protocol") != PROTOCOL
        or not isinstance(value.get("python"), str)
        or not isinstance(value.get("databricks"), str)
        or not _valid_hook_snapshot(value.get("hooks"))
        or not isinstance(value.get("retiring", []), list)
        or any(
            not isinstance(record, str) and not _valid_hook_snapshot(record)
            for record in value.get("retiring", [])
        )
    ):
        raise RuntimeError(f"Unrecognized UG hook ownership record: {path}")
    return value


def _remove_owned(doc: dict, manifest: dict | None) -> None:
    if manifest is None:
        return
    hooks = doc.get("hooks", {})
    for record in [manifest["hooks"], *manifest.get("retiring", [])]:
        # Legacy journals recorded only runtime paths; newer ones retain exact hook definitions.
        groups_by_event = hook_groups(record) if isinstance(record, str) else record
        for event, groups in groups_by_event.items():
            existing = hooks.get(event, [])
            kept = [entry for entry in existing if entry not in groups]
            if kept:
                hooks[event] = kept
            else:
                hooks.pop(event, None)
    if not hooks:
        doc.pop("hooks", None)


def snapshot() -> dict:
    path = policy_path()
    _protected(path, required=False)
    return tomlkit.parse(path.read_text(encoding="utf-8")) if path.exists() else {}


def configure(
    *,
    enabled: bool = True,
    previous: dict | None = None,
    previous_published: dict | None = None,
) -> None:
    from ucode.ui import print_warning

    try:
        provision(enabled=enabled, previous=previous, previous_published=previous_published)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print_warning(f"Codex managed routing hooks were not provisioned: {exc}")


@contextmanager
def published_configure(*, enabled: bool):
    eligible = not config_io.is_dry_run() and not managed_files.managed_settings_skipped()
    if not eligible:
        yield None
        return
    try:
        previous = snapshot()
        _manifest()
        previous_published = _previous_published_policy()
    except (OSError, RuntimeError, ValueError) as exc:
        from ucode.published_agent_config import EXIT_WRITE, ManagedRunError

        raise ManagedRunError(
            EXIT_WRITE, f"Cannot preserve existing Codex hook policy: {exc}"
        ) from exc

    def compose(text: str | None) -> str | None:
        doc = tomlkit.parse(text) if text is not None else {}
        retained = copy.deepcopy(previous)
        if previous_published is not None:
            _remove_published_settings(retained, previous_published)
        _retain_hook_policy(doc, retained)
        return tomlkit.dumps(doc) if doc or text is not None else None

    yield compose
    if ("codex", str(policy_path())) not in managed_files.preserve_sessions_skips():
        configure(enabled=enabled, previous=previous, previous_published=previous_published)


def _previous_published_policy() -> dict | None:
    marker = managed_files.published_agent_config_marker()
    if marker is None:
        try:
            managed_files.PUBLISHED_AGENT_CONFIG_MARKER_PATH.lstat()
        except FileNotFoundError:
            return None
        raise RuntimeError("The previous published workspace ownership record is unreadable")
    workspace = marker.get("workspace")
    if not isinstance(workspace, str):
        raise RuntimeError("Published workspace ownership has no workspace key")
    from ucode.managed_config import load_managed_configuration, normalize_managed_config
    from ucode.managed_resolve import native_config_section

    raw = load_managed_configuration(workspace)
    if raw is None:
        raise RuntimeError("The previous published workspace configuration is unavailable")
    config = normalize_managed_config(raw)
    entry = (config.get("enabled_agents") or {}).get("codex") or {}
    return native_config_section(entry, "codex", "requirements") or {}


def provision(
    *,
    enabled: bool = True,
    previous: dict | None = None,
    previous_published: dict | None = None,
) -> None:
    """Only an explicit, already elevated global configure may provision trusted code."""
    if (
        not managed_files.machine_wide_only()
        or managed_files.managed_settings_skipped()
        or config_io.is_dry_run()
    ):
        return
    if not system_cross_os.is_admin():
        raise RuntimeError(
            "Codex managed routing hooks require administrator-run ug configure --global."
        )
    _publish(enabled=enabled, previous=previous, previous_published=previous_published)


def _publish(
    *,
    enabled: bool,
    previous: dict | None = None,
    previous_published: dict | None = None,
) -> None:
    path = policy_path()
    _protected(path, required=False)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    _protected(path.parent)
    lock_path = path.with_name(".ug-routing-hooks.lock")
    _protected(lock_path, required=False)
    with lock_path.open("a+b") as lock:
        acquire_exclusive_file_lock(lock, timeout=30)
        try:
            _reconcile(enabled=enabled, previous=previous, previous_published=previous_published)
        finally:
            release_file_lock(lock)


def _reconcile(
    *,
    enabled: bool,
    previous: dict | None = None,
    previous_published: dict | None = None,
) -> None:
    path = policy_path()
    manifest = _manifest()
    doc = snapshot()
    before = copy.deepcopy(doc)
    _remove_owned(doc, manifest)
    if previous is not None:
        _remove_owned(previous, manifest)
        if previous_published is not None:
            _remove_published_settings(previous, previous_published)
        _retain_hook_policy(doc, previous)
    if enabled:
        python, cli = _runtime()
        groups = hook_groups(python)
        table = doc.setdefault("hooks", {})
        for event, entries in groups.items():
            table[event] = [*table.get(event, []), *entries]
        next_manifest = {"protocol": PROTOCOL, "python": python, "databricks": cli, "hooks": groups}
    else:
        next_manifest = None
    if not enabled and manifest is None and previous is None:
        return
    if doc == before and next_manifest == manifest:
        return
    manifest_path = path.with_name(MANIFEST_NAME)
    if next_manifest is not None:
        retiring = [manifest["hooks"], *manifest.get("retiring", [])] if manifest else []
        # The journal covers both sides of a runtime update, including an interrupted write.
        _write_public(manifest_path, json.dumps({**next_manifest, "retiring": retiring}))
    _write_public(path, tomlkit.dumps(doc))
    if next_manifest is None and manifest is not None:
        manifest_path.unlink()
    elif next_manifest is not None:
        _write_public(manifest_path, json.dumps(next_manifest))


def _retain_hook_policy(doc: dict, previous: dict) -> None:
    table = doc.setdefault("hooks", {})
    for event, entries in previous.get("hooks", {}).items():
        if event in _EVENTS or isinstance(entries, list):
            table[event] = [
                *table.get(event, []),
                *(entry for entry in entries if entry not in table.get(event, [])),
            ]
        elif event not in table:
            table[event] = entries
    if not table:
        doc.pop("hooks", None)
    if "allow_managed_hooks_only" in previous and "allow_managed_hooks_only" not in doc:
        doc["allow_managed_hooks_only"] = previous["allow_managed_hooks_only"]
    for name in ("features", "feature_requirements"):
        if "hooks" in previous.get(name, {}) and "hooks" not in doc.get(name, {}):
            doc.setdefault(name, {})["hooks"] = previous[name]["hooks"]


def _remove_published_settings(previous: dict, published: dict) -> None:
    for path in (
        ("hooks",),
        ("allow_managed_hooks_only",),
        ("features", "hooks"),
        ("feature_requirements", "hooks"),
    ):
        current = previous
        for key in path[:-1]:
            if not isinstance(current, MutableMapping):
                break
            current = current.get(key)
        else:
            parent = published
            for key in path[:-1]:
                if not isinstance(parent, Mapping):
                    break
                parent = parent.get(key)
            else:
                key = path[-1]
                if (
                    not isinstance(current, MutableMapping)
                    or not isinstance(parent, Mapping)
                    or key not in current
                    or key not in parent
                ):
                    continue
                remaining = _without_published_value(current[key], parent[key])
                if remaining is _MISSING:
                    current.pop(key, None)
                else:
                    current[key] = remaining


def _without_published_value(current: object, published: object) -> object:
    if isinstance(current, MutableMapping) and isinstance(published, Mapping):
        for key, value in published.items():
            if key not in current:
                continue
            remaining = _without_published_value(current[key], value)
            if remaining is _MISSING:
                current.pop(key, None)
            else:
                current[key] = remaining
        return current if current else _MISSING
    if isinstance(current, MutableSequence) and isinstance(published, list):
        remaining = list(current)
        for value in published:
            try:
                remaining.remove(value)
            except ValueError:
                pass
        return remaining if remaining else _MISSING
    return _MISSING if current == published else current


def revert() -> None:
    if _manifest() is None or config_io.is_dry_run():
        return
    if not system_cross_os.is_admin():
        raise RuntimeError(
            "Run ug revert as administrator to remove UG's managed Codex routing hooks."
        )
    _publish(enabled=False)


def available() -> bool:
    try:
        manifest = _manifest()
        if manifest is None or manifest["hooks"] != hook_groups(manifest["python"]):
            return False
        python = Path(manifest["python"])
        _protected_runtime(python)
        _protected_runtime(Path(manifest["databricks"]))
        path = policy_path()
        _protected(path)
        doc = tomlkit.parse(path.read_text(encoding="utf-8"))
        return all(
            entry in doc.get("hooks", {}).get(event, [])
            for event, groups in manifest["hooks"].items()
            for entry in groups
        )
    except (OSError, RuntimeError, ValueError):
        return False


def _validate_launch(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Invalid managed routing session")
    value = {"prompt_route_launch": False, **value}
    if set(value) != {
        "protocol",
        "pid",
        "host",
        "profile",
        "use_pat",
        "provider",
        "models",
        "prompt_route_launch",
    }:
        raise ValueError("Invalid managed routing session")
    if value["protocol"] != PROTOCOL or type(value["pid"]) is not int or value["pid"] <= 0:
        raise ValueError("Invalid managed routing session owner")
    host = value["host"]
    if not isinstance(host, str) or len(host) > 2048:
        raise ValueError("Invalid workspace")
    parsed = urlsplit(host)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.fragment
        or any(c.isspace() or ord(c) < 32 for c in host)
    ):
        raise ValueError("Invalid workspace")
    if type(value["prompt_route_launch"]) is not bool:
        raise ValueError("Invalid prompt routing selection")
    if type(value["use_pat"]) is not bool:
        raise ValueError("Invalid authentication selection")
    for name in ("profile", "provider"):
        item = value[name]
        if item is not None and (
            not isinstance(item, str)
            or not item
            or len(item) > 256
            or any(ord(c) < 32 for c in item)
        ):
            raise ValueError(f"Invalid {name}")
    models = value["models"]
    if (
        not isinstance(models, list)
        or len(models) > 1000
        or any(
            not isinstance(model, str)
            or not model
            or len(model) > 512
            or any(ord(c) < 32 for c in model)
            for model in models
        )
    ):
        raise ValueError("Invalid model inventory")
    return value


def write_session(
    controls: Path, state: dict, models: list[str], pid: int, *, prompt_route_launch: bool = False
) -> None:
    from ucode.custom_oauth import state_cli_profile

    value = _validate_launch(
        {
            "protocol": PROTOCOL,
            "pid": pid,
            "host": state["workspace"],
            "profile": state_cli_profile(state),
            "use_pat": bool(state.get("use_pat")),
            "provider": state.get("_codex_launch_provider"),
            "models": models,
            "prompt_route_launch": prompt_route_launch,
        }
    )
    config_io.atomic_write_json(controls.parent / SESSION_NAME, value)


def _read_session(controls: Path) -> dict:
    if not controls.is_absolute():
        raise ValueError("Session controls must be absolute")
    path = controls.parent / SESSION_NAME
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or (
        sys.platform != "win32" and (parent.st_uid != os.getuid() or parent.st_mode & 0o077)
    ):
        raise ValueError("Managed routing requires a private session directory")
    for file in (controls, path):
        info = file.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size > 1024 * 1024
            or (sys.platform != "win32" and info.st_uid != os.getuid())
        ):
            raise ValueError("Invalid managed routing session file")
    return _validate_launch(json.loads(path.read_text(encoding="utf-8")))


def _parent(pid: int) -> tuple[int, str]:
    if sys.platform == "win32":
        return _windows_parent(pid)
    result = subprocess_cross_os.run(
        ["/bin/ps", "-p", str(pid), "-o", "ppid=", "-o", "comm="],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=5,
        check=True,
        text=True,
    )
    parent, command = result.stdout.strip().split(maxsplit=1)
    return int(parent), Path(command).name


def _windows_parent(pid: int) -> tuple[int, str]:
    if sys.platform != "win32":
        raise OSError("Windows process inspection requires Windows")
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
    kernel.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_last_error(), "Cannot inspect hook process owner")
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        found = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while found:
            if entry.th32ProcessID == pid:
                return entry.th32ParentProcessID, entry.szExeFile.lower()
            found = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    raise ValueError("Hook owner process has exited")


def _owns_hook(pid: int) -> bool:
    current = os.getppid()
    for _ in range(4):
        parent, command = _parent(current)
        if command in ("codex", "codex.exe"):
            if current == pid:
                return True
            wrapper_parent, wrapper = _parent(parent)
            if wrapper not in ("node", "node.exe"):
                return False
            return parent == pid or (
                wrapper_parent == pid and _parent(wrapper_parent)[1] in ("cmd", "cmd.exe")
            )
        if command not in ("sh", "bash", "dash", "zsh", "cmd", "cmd.exe"):
            return False
        current = parent
    return False


def main() -> None:
    # No argv, import path or executable from launch data is ever evaluated.
    if len(sys.argv) != 2 or sys.argv[1] not in {"wait-agent", *(op for op, _ in _EVENTS.values())}:
        raise SystemExit(2)
    from ucode.smart_routing.session_env import SESSION_ENV_VAR

    controls = os.environ.get(SESSION_ENV_VAR)
    if not controls:
        return
    try:
        launch = _read_session(Path(controls))
        if not _owns_hook(launch["pid"]):
            return
        manifest = _manifest()
        if manifest is None or not available():
            return
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return
    os.environ["PATH"] = str(Path(manifest["databricks"]).parent)
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", "DATABRICKS_BEARER_COMMAND"):
        os.environ.pop(key, None)
    os.environ["PYTHONNOUSERSITE"] = "1"
    from ucode import databricks

    cli = manifest["databricks"]
    databricks._DISCOVERED_DATABRICKS_CLIS_ORDERED = [
        (cli, databricks._read_databricks_cli_version(cli))
    ]
    from ucode import tls
    from ucode.smart_routing import orchestrator
    from ucode.workspace import pin, split_workspace_key

    tls.apply()
    host, workspace_id = split_workspace_key(launch["host"])
    if workspace_id:
        pin(host, workspace_id)
    operation = sys.argv[1]
    if operation in ("route-subagent", "wait-agent"):
        from ucode.cli import codex_router_hook_cmd

        codex_router_hook_cmd(
            operation,
            host=launch["host"],
            profile=launch["profile"],
            use_pat=launch["use_pat"],
            provider=launch["provider"],
            model=launch["models"],
            workspace_id=workspace_id,
        )
        return
    if not orchestrator.feature_enabled(agent="codex"):
        return
    try:
        payload = json.load(sys.stdin)
        expected = {
            "orchestrate-prompt": "UserPromptSubmit",
            "orchestrate-start": "SessionStart",
            "orchestrate-end": "SessionEnd",
        }[operation]
        if not isinstance(payload, dict) or payload.get("hook_event_name") != expected:
            return
        output = orchestrator.hook_output(
            payload,
            agent="codex",
            launch=(
                {**launch, "started_at": time.monotonic()}
                if launch["prompt_route_launch"]
                else None
            ),
        )
    except (OSError, ValueError):
        return
    if output is not None:
        print(json.dumps(output))


if __name__ == "__main__":
    main()
