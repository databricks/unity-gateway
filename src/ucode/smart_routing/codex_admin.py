"""Fixed administrator-owned hooks for published Codex configurations."""

from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import tomlkit

from ucode import managed_files
from ucode.agents.desktop.codex_diagnostics import AdapterDiagnostics, record_spawn_hook
from ucode.os_compatibility import subprocess_cross_os, system_cross_os, windows_machine_paths

MODULE = "ucode.smart_routing.codex_admin"
LAUNCH_ENV = "UG_CODEX_MANAGED_ROUTING"
PROTOCOL = 1
_EVENTS = {
    "PreToolUse": ("route-subagent", "Agent|.*spawn_agent$"),
    "UserPromptSubmit": ("orchestrate-prompt", None),
    "SessionStart": ("orchestrate-start", "startup|resume|compact"),
    "SessionEnd": ("orchestrate-end", None),
}
_MAX_DESKTOP_HOOK_INPUT = 1_048_576
_MACOS_ETC_PATH = Path("/etc")
_MACOS_PRIVATE_ETC_PATH = Path("/private/etc")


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
        roots = (
            system_cross_os.windows_program_files_dir(),
            system_cross_os.windows_program_data_dir(),
        )
        boundary = next((root for root in roots if candidate.is_relative_to(root)), None)
        if boundary is None:
            raise RuntimeError(
                f"Administrator path must be under Program Files or ProgramData: {path}"
            )
        for part in (candidate, *candidate.parents):
            if not windows_machine_paths.is_admin_owned(part):
                raise RuntimeError(f"Path must be administrator-owned and protected: {part}")
            if part == boundary:
                break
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


def _protected_cli(path: Path) -> None:
    _protected_runtime(path)
    with path.open("rb") as binary:
        magic = binary.read(4)
    if not (
        magic.startswith((b"\x7fELF", b"MZ"))
        or magic
        in {
            b"\xfe\xed\xfa\xce",
            b"\xfe\xed\xfa\xcf",
            b"\xce\xfa\xed\xfe",
            b"\xcf\xfa\xed\xfe",
            b"\xca\xfe\xba\xbe",
            b"\xbe\xba\xfe\xca",
            b"\xca\xfe\xba\xbf",
            b"\xbf\xba\xfe\xca",
        }
    ):
        raise RuntimeError(f"Databricks CLI must be a protected native executable: {path}")


def _runtime() -> tuple[str, str]:
    """Select only protected code and fixed CLI paths before publishing a trusted hook."""
    python = Path(os.path.abspath(sys.executable))
    _protected_runtime(python)
    _protected(Path(sys.prefix))
    _protected(Path(__file__).resolve())
    # Isolated Python still processes site .pth files; inspect import roots before probing.
    visited: set[Path] = set()
    for value in sys.path:
        if not value:
            continue
        root = Path(value)
        if not root.is_absolute():
            raise RuntimeError(f"Untrusted Python import path: {root}")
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
    if sys.platform == "win32":
        candidates = [
            Path(sys.prefix) / "Scripts/databricks.exe",
            system_cross_os.windows_program_files_dir() / "UnityGateway/bin/databricks.exe",
        ]
    else:
        candidates = [
            Path(sys.prefix) / "bin/databricks",
            Path("/usr/local/bin/databricks"),
            Path("/usr/bin/databricks"),
            Path("/opt/homebrew/bin/databricks"),
        ]
    for cli in candidates:
        if cli.is_file():
            _protected_cli(cli)
            break
    else:
        raise RuntimeError("A protected Databricks CLI is required for managed Codex routing.")
    probe = subprocess_cross_os.run(
        [str(python), "-I", "-c", "import ucode.smart_routing.codex_admin as m; print(m.__file__)"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=True,
        text=True,
    )
    if Path(probe.stdout.strip()).resolve() != Path(__file__).resolve():
        raise RuntimeError("Install Unity Gateway in the protected shared Python environment.")
    return str(python), str(cli)


def hook_groups(python: str, cli: str) -> dict[str, list[dict]]:
    result: dict[str, list[dict]] = {}
    for event, (operation, matcher) in _EVENTS.items():
        argv = [python, "-I", "-m", MODULE, operation, cli]
        group = {
            "hooks": [
                {
                    "type": "command",
                    "command": shlex.join(argv),
                    "command_windows": subprocess.list2cmdline(argv),
                    "timeout": 5 if event == "SessionEnd" else 35,
                }
            ]
        }
        if matcher:
            group["matcher"] = matcher
        result[event] = [group]
    argv = [python, "-I", "-m", MODULE, "wait-agent", cli]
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


def add_hooks(requirements: dict) -> None:
    """Merge fixed UG hooks with the current published administrator policy."""
    native = requirements.get("hooks", {})
    if not isinstance(native, dict):
        raise ValueError("Codex hooks must be a table")
    for event in _EVENTS:
        if event in native and not isinstance(native[event], list):
            raise ValueError(f"Codex hooks.{event} must be an array")
    for event, entries in hook_groups(*_runtime()).items():
        current = native.setdefault(event, [])
        current.extend(entry for entry in entries if entry not in current)
    requirements["hooks"] = native


def available() -> bool:
    """Detect published managed hooks, failing closed on malformed or unsafe UG policy."""
    path = policy_path()
    try:
        doc = tomlkit.parse(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    features = doc.get("features")
    if isinstance(features, dict) and features.get("hooks") is False:
        raise RuntimeError("Codex hooks are disabled by administrator policy.")
    hooks = doc.get("hooks", {})
    if MODULE not in str(hooks):
        return False
    _protected(path)
    try:
        groups = hook_groups(*_runtime())
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("The managed Codex hook runtime check timed out.") from exc
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"The managed Codex hook runtime check failed (exit {exc.returncode})."
        ) from exc
    for event, expected in groups.items():
        installed = hooks.get(event) if isinstance(hooks, dict) else None
        if not isinstance(installed, list) or any(group not in installed for group in expected):
            raise RuntimeError(
                "Invalid managed Codex routing policy for the protected shared UG installation."
            )
    return True


def launch_data(state: dict, models: list[str], *, prompt_route_launch: bool) -> str:
    from ucode.custom_oauth import state_cli_profile
    from ucode.smart_routing.codex_hooks import codex_model_location

    value = _validate_launch(
        {
            "protocol": PROTOCOL,
            "pid": os.getpid(),
            "host": state["workspace"],
            "profile": state_cli_profile(state),
            "use_pat": bool(state.get("use_pat")),
            "provider": state.get("_codex_launch_provider"),
            "models": models,
            "model_location": codex_model_location(state),
            "prompt_route_launch": prompt_route_launch,
        }
    )
    encoded = json.dumps(value, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > 16_384:
        raise ValueError("Managed routing launch data is too large")
    return encoded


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
        "model_location",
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
    for name in ("profile", "provider", "model_location"):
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
            if current == pid or parent == pid:
                return True
            wrapper_parent, wrapper = _parent(parent)
            if wrapper not in ("node", "node.exe"):
                return False
            return parent == pid or wrapper_parent == pid
        if command not in ("sh", "bash", "dash", "zsh", "cmd", "cmd.exe"):
            return False
        current = parent
    return False


def pin_cli(cli: Path) -> None:
    from ucode import databricks

    databricks._DISCOVERED_DATABRICKS_CLIS_ORDERED = [
        (str(cli), databricks._read_databricks_cli_version(str(cli)))
    ]


def _desktop_payload(diagnostics: AdapterDiagnostics | None = None) -> dict | None:
    failure_reason = "invalid_payload"
    try:
        data = sys.stdin.buffer.read(_MAX_DESKTOP_HOOK_INPUT + 1)
        if len(data) > _MAX_DESKTOP_HOOK_INPUT:
            record_spawn_hook(diagnostics, "payload", "invalid_payload", success=False)
            return None
        payload = json.loads(data)
        if not isinstance(payload, dict) or not payload.get("session_id"):
            record_spawn_hook(diagnostics, "payload", "invalid_payload", success=False)
            return None
        record_spawn_hook(diagnostics, "payload", "accepted", success=True)
        failure_reason = "invalid_transcript"
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
        transcript = Path(payload["transcript_path"]).resolve()
        if not transcript.is_relative_to((home / "sessions").resolve()):
            record_spawn_hook(diagnostics, "preflight", "invalid_transcript", success=False)
            return None
        with transcript.open("rb") as stream:
            record = json.loads(stream.readline(_MAX_DESKTOP_HOOK_INPUT))
        if not isinstance(record, dict):
            record_spawn_hook(diagnostics, "preflight", "invalid_transcript", success=False)
            return None
        metadata = record.get("payload")
        if (
            record.get("type") != "session_meta"
            or not isinstance(metadata, dict)
            or metadata.get("id") != payload["session_id"]
            or (
                metadata.get("originator") not in ("Codex Desktop", "codex_work_desktop")
                and not _bound_desktop_child(payload["session_id"])
            )
            or metadata.get("model_provider") != "Databricks"
        ):
            record_spawn_hook(diagnostics, "preflight", "invalid_transcript", success=False)
            return None
        record_spawn_hook(diagnostics, "preflight", "accepted", success=True)
        return payload
    except (OSError, AttributeError, KeyError, TypeError, ValueError) as exc:
        record_spawn_hook(diagnostics, "error", failure_reason, success=False, error=exc)
        return None


def _bound_desktop_child(thread_id: str) -> bool:
    from ucode.agents.desktop.codex_app_server import is_bound_child

    return is_bound_child(thread_id)


def main(*, diagnostics: AdapterDiagnostics | None = None) -> None:
    started_at = time.monotonic()
    if diagnostics is None and sys.argv[1:2] == ["route-subagent"]:
        diagnostics = AdapterDiagnostics()
    record_spawn_hook(diagnostics, "entry", "accepted")
    if len(sys.argv) != 3 or sys.argv[1] not in {"wait-agent", *(op for op, _ in _EVENTS.values())}:
        record_spawn_hook(diagnostics, "entry", "invalid_launch", success=False)
        raise SystemExit(2)
    from ucode.smart_routing.session_env import SESSION_ENV_VAR

    operation = sys.argv[1]
    raw = os.environ.get(LAUNCH_ENV, "")
    desktop_spawn = (
        operation == "route-subagent" and not raw and not os.environ.get(SESSION_ENV_VAR)
    )
    desktop_payload = _desktop_payload(diagnostics) if desktop_spawn else None
    if desktop_spawn and desktop_payload is None:
        return
    if not desktop_spawn and (not raw or len(raw.encode("utf-8")) > 16_384):
        record_spawn_hook(diagnostics, "entry", "invalid_launch", success=False)
        return
    failure_reason = "invalid_launch"
    try:
        launch = None if desktop_spawn else _validate_launch(json.loads(raw))
        if launch is not None and not _owns_hook(launch["pid"]):
            record_spawn_hook(diagnostics, "entry", "invalid_launch", success=False)
            return
        failure_reason = "invalid_cli"
        cli = Path(sys.argv[2])
        _protected_cli(cli)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        record_spawn_hook(diagnostics, "error", failure_reason, success=False, error=exc)
        return
    os.environ["PATH"] = str(cli.parent)
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", "DATABRICKS_BEARER_COMMAND"):
        os.environ.pop(key, None)
    os.environ["PYTHONNOUSERSITE"] = "1"
    if operation == "wait-agent":
        from ucode.cli import codex_router_hook_cmd

        codex_router_hook_cmd(operation)
        return
    if launch is None:
        from ucode.agents.desktop import codex_routing

        codex_routing.main(managed_cli=cli, payload=desktop_payload, diagnostics=diagnostics)
        return
    controls = os.environ.get(SESSION_ENV_VAR)
    if not controls:
        record_spawn_hook(diagnostics, "binding", "invalid_binding", success=False)
        return
    try:
        path = Path(controls)
        if not path.is_absolute():
            record_spawn_hook(diagnostics, "binding", "invalid_binding", success=False)
            return
        parent = path.parent.lstat()
        info = path.lstat()
        if (
            not stat.S_ISDIR(parent.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_size > 1024 * 1024
        ):
            record_spawn_hook(diagnostics, "binding", "invalid_binding", success=False)
            return
        if sys.platform != "win32" and (
            parent.st_uid != os.getuid() or parent.st_mode & 0o077 or info.st_uid != os.getuid()
        ):
            record_spawn_hook(diagnostics, "binding", "invalid_binding", success=False)
            return
    except (OSError, ValueError) as exc:
        record_spawn_hook(diagnostics, "error", "invalid_binding", success=False, error=exc)
        return
    record_spawn_hook(diagnostics, "binding", "accepted", success=True)
    from ucode import tls
    from ucode.smart_routing import orchestrator
    from ucode.workspace import pin, split_workspace_key

    pin_cli(cli)
    tls.apply()
    host, workspace_id = split_workspace_key(launch["host"])
    if workspace_id:
        pin(host, workspace_id)
    if operation == "route-subagent":
        from ucode.cli import codex_router_hook_cmd

        codex_router_hook_cmd(
            operation,
            host=launch["host"],
            profile=launch["profile"],
            use_pat=launch["use_pat"],
            provider=launch["provider"],
            model_location=launch["model_location"],
            model=launch["models"],
            workspace_id=workspace_id,
        )
        record_spawn_hook(diagnostics, "return", "accepted")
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
            launch={**launch, "started_at": started_at} if launch["prompt_route_launch"] else None,
        )
    except (OSError, ValueError):
        return
    if output is not None:
        print(json.dumps(output))


if __name__ == "__main__":
    main()
