"""Launch a packaged Windows app in the session environment and drive it with UI Automation."""

import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from .harness import (
    WindowsJob,
    codex_desktop_diagnostic_environment,
    process_group_options,
    stop_process,
)

UIA_CLIENT = Path(__file__).with_name("windows_uia.ps1")
# How long each screen gets to show the control a step waits for.
STEP_TIMEOUT = 60
BUNDLED_CODEX_ENTRY_LIMIT = 20_000
BUNDLED_CODEX_CANDIDATE_LIMIT = 16
BUNDLED_CODEX_CANDIDATE_PATH_LIMIT = 4096


def windows_bundled_codex(
    package_root: Path,
    *,
    record_inventory: Callable[[dict], None] | None = None,
    resources: Path | None = None,
) -> Path:
    root = package_root.resolve(strict=True)
    assert root.is_dir(), "Installed Desktop package directory is missing"

    candidates = []
    named_candidates = []
    pending = [root]
    visited = 0
    while pending:
        current = pending.pop()
        assert current.resolve().is_relative_to(root), (
            "Desktop package directory is outside its root"
        )
        with os.scandir(current) as entries:
            for entry in entries:
                visited += 1
                assert visited <= BUNDLED_CODEX_ENTRY_LIMIT, (
                    "Desktop package discovery limit exceeded"
                )
                path = Path(entry.path)
                if entry.name.casefold() == "codex.exe":
                    named_candidates.append(path)
                if path.is_symlink() or path.is_junction():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                    continue
                if entry.name.casefold() != "codex.exe" or not path.resolve().is_relative_to(root):
                    continue
                with path.open("rb") as stream:
                    header = stream.read(64)
                    if len(header) != 64 or header[:2] != b"MZ":
                        continue
                    offset = int.from_bytes(header[60:64], "little")
                    if not 64 <= offset <= 1_048_576:
                        continue
                    stream.seek(offset)
                    pe = stream.read(24)
                    if len(pe) != 24 or pe[:4] != b"PE\0\0":
                        continue
                    machine = int.from_bytes(pe[4:6], "little")
                    characteristics = int.from_bytes(pe[22:24], "little")
                    if (
                        machine in {0x14C, 0x8664, 0xAA64}
                        and characteristics & 2
                        and not characteristics & 0x2000
                    ):
                        candidates.append(path)
    if record_inventory is not None:
        paths = []
        for candidate in candidates:
            relative = candidate.relative_to(root).as_posix()
            if len(relative) <= BUNDLED_CODEX_CANDIDATE_PATH_LIMIT:
                paths.append(relative)
                if len(paths) == BUNDLED_CODEX_CANDIDATE_LIMIT:
                    break
        record_inventory(
            {
                "scan_complete": True,
                "entry_count": visited,
                "entry_limit": BUNDLED_CODEX_ENTRY_LIMIT,
                "candidate_count": len(candidates),
                "eligible_candidate_paths": sorted(paths),
                "candidate_paths_truncated": len(candidates) != len(paths),
            }
        )
    if resources is None:
        assert len(candidates) == 1, (
            "Expected exactly one native codex.exe inside the installed Desktop MSIX package; "
            f"found {len(candidates)}. Verify the installed pinned package/runtime layout."
        )
        return candidates[0]

    assert ".." not in resources.parts, "Pinned resources path contains parent traversal"
    location = resources.absolute()
    assert location.is_relative_to(root), "Pinned resources must be inside the installed package"
    relative = location.relative_to(root)
    current = root
    for part in relative.parts:
        current /= part
        assert not current.is_symlink() and not current.is_junction(), (
            "Pinned resources cannot be linked"
        )
    assert current.resolve().is_relative_to(root), (
        "Pinned resources must be inside the installed package"
    )
    assert current.is_dir(), "Installed Desktop resources directory is missing"
    expected = (relative / "codex.exe").as_posix().casefold()
    origins = [
        path
        for path in named_candidates
        if path.relative_to(root).as_posix().casefold() == expected
    ]
    assert len(origins) == 1, (
        "Expected exactly one canonical codex.exe in the pinned resources directory; "
        f"found {len(origins)}"
    )
    selected = [
        path for path in candidates if path.relative_to(root).as_posix().casefold() == expected
    ]
    assert len(selected) == 1, "Pinned resources codex.exe is not a PE-qualified native executable"
    return selected[0]


def _job_process_ids(job: WindowsJob) -> list[int]:
    import ctypes

    class ProcessIds(ctypes.Structure):
        _fields_ = [
            ("assigned", ctypes.c_uint32),
            ("listed", ctypes.c_uint32),
            ("ids", ctypes.c_size_t * 256),
        ]

    info = ProcessIds()
    if not job._kernel32.QueryInformationJobObject(
        job.handle, 3, ctypes.byref(info), ctypes.sizeof(info), None
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    assert info.assigned == info.listed <= 256, "Desktop job process inventory was truncated"
    return list(info.ids[: info.listed])


def _process_image(pid: int) -> Path | None:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:
            return None
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return Path(buffer.value)
    finally:
        kernel.CloseHandle(handle)


def _visible_window_process_ids() -> set[int]:
    import ctypes
    from ctypes import wintypes

    user = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    processes = set()

    @callback_type
    def visit(window, _):
        if user.IsWindowVisible(window):
            pid = wintypes.DWORD()
            user.GetWindowThreadProcessId(window, ctypes.byref(pid))
            if pid.value:
                processes.add(pid.value)
        return True

    if not user.EnumWindows(visit, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return processes


def _select_gui_pid(images: dict[int, Path], visible: set[int], executable: Path) -> int | None:
    expected = str(executable.resolve()).casefold()
    candidates = [
        pid
        for pid, image in images.items()
        if pid in visible and str(image.resolve()).casefold() == expected
    ]
    assert len(candidates) <= 1, "Multiple owned Desktop GUI processes are visible"
    return candidates[0] if candidates else None


# The per-user AppX repository that Get-AppxPackage reads. Querying it through that cmdlet took
# over 60 s on hosted Windows runners in 20 of 141 runs; the registry read is immediate.
APPX_PACKAGES_KEY = (
    r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion"
    r"\AppModel\Repository\Packages"
)


def _installed_package(package: str) -> tuple[str, str]:
    """Return the newest installed version of ``package`` and its install folder."""
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPX_PACKAGES_KEY) as packages:
        names = [
            winreg.EnumKey(packages, index) for index in range(winreg.QueryInfoKey(packages)[0])
        ]
        # Full names are <name>_<version>_<architecture>_<resource id>_<publisher id>. Resource and
        # split packages share the name and version but have a resource id and no executable.
        matches = [
            name for name in names if name.split("_")[0] == package and name.split("_")[3:4] == [""]
        ]
        assert matches, f"{package} is not installed"
        full_name = max(
            matches, key=lambda name: tuple(int(part) for part in name.split("_")[1].split("."))
        )
        with winreg.OpenKey(packages, full_name) as key:
            location, _ = winreg.QueryValueEx(key, "PackageRootFolder")
    return full_name.split("_")[1], location


def _sandbox_file_state(path: Path, *, config: bool) -> dict:
    try:
        stat = path.stat()
        text = path.read_text(encoding="utf-8-sig")
        data = tomllib.loads(text) if config else json.loads(text)
    except FileNotFoundError:
        return {"exists": False}
    except OSError as error:
        return {"exists": None, "error": type(error).__name__}
    except (UnicodeError, ValueError) as error:
        return {"exists": True, "error": type(error).__name__}
    result = {
        "exists": True,
        "modified_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(
            timespec="milliseconds"
        ),
    }
    if not isinstance(data, dict):
        result["error"] = "invalid-shape"
    elif config:
        windows = data.get("windows") if isinstance(data.get("windows"), dict) else {}
        mode = windows.get("sandbox")
        result["mode"] = mode if mode in (None, "elevated", "unelevated", "mxc") else "invalid"
        features = data.get("features") if isinstance(data.get("features"), dict) else {}
        result["features"] = {
            name: value
            for name in (
                "experimental_windows_sandbox",
                "elevated_windows_sandbox",
                "enable_experimental_windows_sandbox",
                "prefer_mxc",
            )
            if type(value := features.get(name)) is bool
        }
    else:
        version = data.get("version")
        result["version"] = version if type(version) is int else None
    return result


def _windows_sandbox_account(api, name: str) -> dict:
    import ctypes
    from ctypes import wintypes

    class UserInfo(ctypes.Structure):
        _fields_ = [
            ("name", wintypes.LPWSTR),
            ("password", wintypes.LPWSTR),
            ("password_age", wintypes.DWORD),
            ("privilege", wintypes.DWORD),
            ("home_dir", wintypes.LPWSTR),
            ("comment", wintypes.LPWSTR),
            ("flags", wintypes.DWORD),
            ("script_path", wintypes.LPWSTR),
        ]

    buffer = ctypes.c_void_p()
    status = api.NetUserGetInfo(None, name, 1, ctypes.byref(buffer))
    if status == 2221:
        return {"exists": False}
    if status != 0:
        return {"exists": None, "error_code": status}
    if not buffer.value:
        return {"exists": None, "error": "empty-response"}
    try:
        info = ctypes.cast(buffer, ctypes.POINTER(UserInfo)).contents
        return {"exists": True, "disabled": bool(info.flags & 0x0002)}
    finally:
        api.NetApiBufferFree(buffer)


def _sandbox_receipt_state(text: str, home: Path) -> dict:
    try:
        data = json.loads(text)
    except ValueError:
        return {"exists": True, "error": "invalid-json"}
    if not isinstance(data, dict):
        return {"exists": True, "error": "invalid-shape"}
    runtime = data.get("runtime")
    if not isinstance(runtime, dict):
        return {"exists": True, "runtime_present": False}
    configured_home = data.get("codex_home")
    entries = runtime.get("accounts")
    if not isinstance(entries, list):
        return {"exists": True, "error": "invalid-accounts"}
    accounts = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("account") not in ("offline", "online"):
            continue
        accounts[entry["account"]] = {
            "alias_present": isinstance(entry.get("alias_path"), str) and bool(entry["alias_path"]),
            "cleanup_pending": entry.get("cleanup_logon_pending") is True,
        }
    try:
        home_matches = isinstance(configured_home, str) and os.path.normcase(
            str(Path(configured_home).resolve())
        ) == os.path.normcase(str((home / ".codex").resolve()))
    except (OSError, RuntimeError, ValueError):
        home_matches = None
    return {
        "exists": True,
        "home_matches": home_matches,
        "ready_package_present": isinstance(runtime.get("ready_package"), str)
        and bool(runtime["ready_package"]),
        "retiring": runtime.get("retiring") is not None,
        "accounts": accounts,
    }


def _windows_machine_provisioning(home: Path) -> dict:
    if os.name != "nt":
        return {"status": "unsupported"}
    import ctypes
    import winreg
    from ctypes import wintypes

    try:
        api = ctypes.WinDLL("netapi32", use_last_error=True)
        api.NetUserGetInfo.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        api.NetUserGetInfo.restype = wintypes.DWORD
        api.NetApiBufferFree.argtypes = [ctypes.c_void_p]
        api.NetApiBufferFree.restype = wintypes.DWORD
        accounts = {
            "offline": _windows_sandbox_account(api, "CodexSandboxOffline"),
            "online": _windows_sandbox_account(api, "CodexSandboxOnline"),
        }
    except OSError as error:
        accounts = {"error": type(error).__name__}
    base = r"SOFTWARE\OpenAI\Codex\WindowsSandboxService"
    registration = {}
    for label, key in (("service", base), ("registered_core", base + r"\RegisteredCore")):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as handle:
                value, value_type = winreg.QueryValueEx(handle, "ProvisionedInstallation")
            if value_type != winreg.REG_SZ or not isinstance(value, str):
                registration[label] = {"exists": True, "error": "invalid-type"}
            else:
                registration[label] = _sandbox_receipt_state(value, home)
        except FileNotFoundError:
            registration[label] = {"exists": False}
        except OSError as error:
            registration[label] = {"exists": None, "error": type(error).__name__}
    return {"accounts": accounts, "registration": registration}


def windows_sandbox_provisioning_snapshot(home: Path) -> dict:
    codex = home / ".codex"
    return {
        "observed_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "config": _sandbox_file_state(codex / "config.toml", config=True),
        "marker": _sandbox_file_state(codex / ".sandbox" / "setup_marker.json", config=False),
        "users_file": _sandbox_file_state(
            codex / ".sandbox-secrets" / "sandbox_users.json", config=False
        ),
        "machine": _windows_machine_provisioning(home),
    }


def record_windows_sandbox_selection(session) -> None:
    pattern = re.compile(
        r"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} codex\.exe\] "
        r"(?:Windows sandbox selection: (?:disabled|unelevated|elevated|mxc)|"
        r"MXC availability: (?:true|false))"
    )
    lines = []
    try:
        for path in sorted((session.home / ".codex" / ".sandbox").glob("sandbox.*.log")):
            lines.extend(
                line
                for line in path.read_text(encoding="utf-8").splitlines()
                if pattern.fullmatch(line)
            )
    except (OSError, UnicodeError) as error:
        session.record(
            "windows-sandbox-selection.json", {"lines": lines, "error": type(error).__name__}
        )
        return
    session.record("windows-sandbox-selection.json", {"lines": lines})


def record_windows_proxy_diagnostics(session) -> None:
    exceptions = {
        "BrokenPipeError",
        "ConnectionError",
        "ConnectionResetError",
        "OSError",
        "RuntimeError",
        "TimeoutError",
        "ValueError",
        "httpcore.ConnectError",
        "httpcore.ConnectTimeout",
        "httpcore2.ConnectError",
        "httpcore2.ConnectTimeout",
        "httpx.ConnectError",
        "httpx.ConnectTimeout",
        "httpx.ReadTimeout",
        "httpx2.ConnectError",
        "httpx2.ConnectTimeout",
        "httpx2.ReadTimeout",
    }
    frame = re.compile(
        r'File "[^"]*[/\\](ucode|mcp|httpx2?|httpcore2?|anyio)[/\\]'
        r'(?:[^"]*[/\\])?([A-Za-z0-9_]+\.py)", line (\d+)'
    )
    events = []
    paths = sorted((session.home / ".ucode" / "mcp-proxy").glob("*/backend.log"))
    try:
        for path in paths:
            for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.lstrip(" |+")
                if line.startswith("Traceback (most recent call last):"):
                    events.append({"kind": "traceback"})
                elif match := frame.match(line):
                    events.append(
                        {
                            "kind": "frame",
                            "package": match[1],
                            "file": match[2],
                            "line": int(match[3]),
                        }
                    )
                elif (name := line.partition(":")[0]) in exceptions:
                    events.append({"kind": "exception", "type": name})
                elif match := re.search(r"\bHTTP ([1-5]\d{2})\b", line):
                    events.append({"kind": "http_status", "status": int(match[1])})
                elif match := re.search(r"\bexited with code (\d+)\b", line):
                    events.append({"kind": "exit_code", "code": int(match[1])})
    except OSError as error:
        session.record(
            "windows-mcp-proxy-diagnostics.json",
            {"log_count": len(paths), "events": events, "error": type(error).__name__},
        )
        return
    session.record(
        "windows-mcp-proxy-diagnostics.json", {"log_count": len(paths), "events": events}
    )


def _redact_app_log(session, text: str) -> str:
    secret = os.environ.get("DATABRICKS_CLIENT_SECRET", "").strip()
    if secret:
        text = text.replace(secret, "<redacted>")
    return session.redact(text)


def _windows_process_start(pid: int) -> str:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        created, exited, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
        return datetime.fromtimestamp(ticks / 10_000_000 - 11_644_473_600, UTC).isoformat(
            timespec="milliseconds"
        )
    finally:
        kernel.CloseHandle(handle)


def _capture_app_log(
    stream, path: Path, events: list[dict], condition: threading.Condition
) -> None:
    with path.open("w", encoding="utf-8") as log:
        for line in stream:
            observed_at = datetime.now(UTC).isoformat(timespec="milliseconds")
            log.write(f"{observed_at} {line}")
            log.flush()
            event = None
            if "stdio_transport_spawned" in line and (match := re.search(r"\bpid=(\d+)", line)):
                pid = int(match.group(1))
                event = {"event": "stdio-transport-spawn", "observed_at": observed_at, "pid": pid}
                try:
                    event["process_started_at"] = _windows_process_start(pid)
                except OSError as error:
                    event["process_start_error"] = str(error)
            elif re.search(r"\bprimary_runtime_install_call_outcome\b", line) and (
                match := re.search(r"(?:^|\s)outcome=([A-Za-z0-9_-]{1,64})(?:\s|$)", line)
            ):
                event = {
                    "event": "primary-runtime-install-outcome",
                    "observed_at": observed_at,
                    "outcome": match.group(1),
                }
            elif match := re.search(
                r"method=windowsSandbox/(readiness|setupStart|setupComplete)\b", line
            ):
                error_code = re.search(r"\berrorCode=(null|-?\d+|[A-Z][A-Z0-9_]*)\b", line)
                event = {
                    "event": match.group(1),
                    "observed_at": observed_at,
                    "error_code": error_code.group(1) if error_code else None,
                }
            elif "app_server_connection.state_changed" in line and re.search(
                r"\bhostId=local(?:\s|$)", line
            ):
                if match := re.search(r"\bcause=(stop_process|start_process)\b", line):
                    event = {"event": match.group(1), "observed_at": observed_at}
                elif re.search(r"\binitialized=true(?:\s|$)", line) and re.search(
                    r"\bnext=connected(?:\s|$)", line
                ):
                    event = {"event": "connected", "observed_at": observed_at}
            elif (
                "response_routed" in line
                and re.search(r"\bmethod=model/list(?:\s|$)", line)
                and re.search(r"\berrorCode=null(?:\s|$)", line)
            ):
                event = {"event": "model/list", "observed_at": observed_at}
            elif "Hosted AppServerManager identity is not ready" in line:
                event = {"event": "identity-not-ready", "observed_at": observed_at}
            if event:
                with condition:
                    events.append(event)
                    condition.notify_all()


def _restart_experiment_summary(timings: list[dict], events: list[dict]) -> dict:
    phases = {
        entry.get("phase"): entry.get("started_at") for entry in timings if entry.get("phase")
    }
    gate = phases.get("restart-experiment-gate-open")
    first = phases.get("first-interaction-start")
    gate_time = datetime.fromisoformat(gate) if gate else None
    first_time = datetime.fromisoformat(first) if first else None
    errors = []
    if gate_time:
        for event in events:
            if event.get("event") != "identity-not-ready":
                continue
            observed = datetime.fromisoformat(event["observed_at"])
            if observed >= gate_time:
                errors.append(
                    {
                        "observed_at": event["observed_at"],
                        "relative_to_first_interaction_ms": (
                            (observed - first_time).total_seconds() * 1000 if first_time else None
                        ),
                    }
                )
    return {
        "gate_opened": gate_time is not None,
        "gate_opened_at": gate,
        "first_interaction_at": first,
        "identity_not_ready_after_gate": errors,
    }


class WindowsUIATimeout(AssertionError, subprocess.TimeoutExpired):
    def __init__(self, timeout: float, stderr: str):
        subprocess.TimeoutExpired.__init__(self, "UI Automation helper", timeout, stderr=stderr)

    def __str__(self) -> str:
        return "UI Automation helper did not respond"


class WindowsUIAProcess:
    def __init__(self, argv: list[str]):
        started = time.monotonic()
        self.stderr = tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace")
        try:
            self.proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self.stderr,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
            )
        except OSError:
            self.stderr.close()
            raise
        self.responses = queue.Queue()
        self.broken = False
        self.ready = False
        self.started = started
        self.init_metrics: dict[str, float] = {}
        self.last_metrics: dict[str, float] = {}
        self.last_diagnostics: dict = {}

        def read_responses():
            for line in self.proc.stdout:
                self.responses.put(line)
            self.responses.put(None)

        self.reader = threading.Thread(target=read_responses, daemon=True)
        self.reader.start()

    def _receive(self, timeout: float) -> dict:
        try:
            line = self.responses.get(timeout=timeout)
        except queue.Empty as error:
            self.broken = True
            try:
                self.stderr.flush()
                self.stderr.seek(0)
                diagnostic = self.stderr.read()[-2000:]
                self.stderr.seek(0, os.SEEK_END)
            except OSError:
                diagnostic = ""
            raise WindowsUIATimeout(timeout, diagnostic) from error
        if line is None:
            self.broken = True
            raise AssertionError("UI Automation helper exited without a response")
        try:
            return json.loads(line)
        except ValueError as error:
            self.broken = True
            raise AssertionError("UI Automation helper returned invalid JSON") from error

    def request(self, command: str, *args: str) -> str:
        self.last_metrics = {}
        self.last_diagnostics = {}
        assert not self.broken, "UI Automation helper is unavailable"
        assert self.proc.poll() is None, "UI Automation helper exited"
        if not self.ready:
            ready = self._receive(60)
            if ready.get("event") != "ready":
                self.broken = True
                raise AssertionError("UI Automation helper did not send a ready event")
            self.init_metrics = ready.get("metrics", {})
            self.init_metrics["process_ready_ms"] = (time.monotonic() - self.started) * 1000
            self.ready = True
        try:
            self.proc.stdin.write(json.dumps({"command": command, "args": args}) + "\n")
            self.proc.stdin.flush()
        except OSError as error:
            self.broken = True
            raise AssertionError("UI Automation helper input closed") from error
        timeout = float(args[2]) + 5 if command in ("click", "wait") else 60
        response = self._receive(timeout)
        self.last_diagnostics = response.get("diagnostics", {})
        metrics = {**self.init_metrics, **response.get("metrics", {})}
        self.last_metrics = {
            key: value
            for key, value in metrics.items()
            if key
            in {
                "init_ms",
                "process_to_script_ms",
                "module_ms",
                "uia_assembly_ms",
                "forms_assembly_ms",
                "root_ms",
                "process_ready_ms",
                "action_ms",
                "wait_ms",
                "click_ms",
                "target_snapshot_ms",
                "picker_new_window_count",
                "picker_refocuses",
                "picker_focus_wait_ms",
                "composer_focus_before_wait",
                "composer_focus_at_first_key",
                "composer_focus_wait_ms",
                "composer_refocuses",
                "composer_replacements",
                "composer_visible_edits",
                "composer_matching_edits",
                "click_to_first_key_ms",
                "polls",
            }
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        }
        assert response["ok"], f"UI Automation {command} failed: {response['error']}"
        return response["output"]

    def close(self) -> None:
        try:
            self.proc.stdin.close()
        except OSError:
            self.broken = True
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.reader.join(timeout=5)
        self.proc.stdout.close()
        self.stderr.seek(0)
        self.stderr_output = self.stderr.read()
        self.stderr.close()


class WindowsApp:
    def __init__(
        self,
        session,
        package: str,
        executable: str,
        name: str,
        *,
        launcher: list[str] | None = None,
    ):
        self.session = session
        self.name = name
        self.log = session.home.parent / f"{name}.log"
        self.powershell = Path(shutil.which("powershell.exe") or "powershell.exe")
        self.timings: list[dict] = []
        self.setup_events: list[dict] = []
        self.setup_condition = threading.Condition()
        self.baseline_sampled = False
        self.version, location = _installed_package(package)
        self.package_root = Path(location).resolve()
        self.executable = str(self.package_root / executable)
        self.launcher = list(launcher or [])

    def __enter__(self):
        self.session.record(f"{self.name}-app.json", {"version": self.version})
        self.session.record(
            "windows-sandbox-prelaunch.json",
            windows_sandbox_provisioning_snapshot(self.session.home),
        )
        started = time.monotonic()
        # A child the app starts can outlive its parent, out of taskkill /T's reach, and keep the
        # app's stdout open; the job lets teardown end every process the app started.
        self.job = WindowsJob() if os.name == "nt" else None
        start = self.job.popen if self.job else subprocess.Popen
        # Chromium exposes its web content to UI Automation only when asked.
        launcher = getattr(self, "launcher", [])
        arguments = (
            [*launcher, self.executable]
            if launcher
            else [self.executable, "--force-renderer-accessibility"]
        )
        self.proc = start(
            arguments,
            env={
                **self.session.env,
                **codex_desktop_diagnostic_environment(self.session.artifacts),
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            **process_group_options(),
        )
        self.reader = threading.Thread(
            target=_capture_app_log,
            args=(self.proc.stdout, self.log, self.setup_events, self.setup_condition),
            daemon=True,
        )
        self.reader.start()
        self.timings.append({"action": "app_spawn", "seconds": time.monotonic() - started})
        started = time.monotonic()
        try:
            self.gui_pid = self._wait_for_gui() if launcher else self.proc.pid
            self.session.record(
                f"{self.name}-gui-process.json",
                {
                    "gui_matches_launcher": self.gui_pid == self.proc.pid,
                    "public_launcher": bool(launcher),
                },
            )
            self.uia_process = WindowsUIAProcess(
                [
                    str(self.powershell),
                    "-NoProfile",
                    "-NonInteractive",
                    "-STA",
                    "-File",
                    str(UIA_CLIENT),
                    "session",
                    str(self.gui_pid),
                ]
            )
        except (OSError, AssertionError, subprocess.SubprocessError):
            try:
                stop_process(self.proc)
            finally:
                if self.job:
                    self.job.close()
                self.reader.join(timeout=5)
                self.proc.stdout.close()
            raise
        self.timings.append({"action": "uia_spawn", "seconds": time.monotonic() - started})
        return self

    def _wait_for_gui(self, timeout: float = STEP_TIMEOUT) -> int:
        report = {
            "success": False,
            "stage": "entry",
            "error_kind": "unexpected",
            "attempt_count": 0,
            "owned_count": 0,
            "visible_count": 0,
            "visible_owned_count": 0,
            "image_query_count": 0,
            "image_found_count": 0,
            "missing_image_count": 0,
            "owned_observed": False,
            "visible_observed": False,
            "counts_truncated": False,
            "image_query_failed": False,
            "failed_candidate_owned": False,
            "failed_candidate_visible": False,
            "winerror_present": False,
            "winerror": 0,
        }
        owned, visible, candidate = set(), set(), None

        def count(field, value, limit=65535):
            report[field] = min(value, limit)
            report["counts_truncated"] |= value > limit

        try:
            assert self.job is not None, "Public Desktop launcher requires an owned Windows job"
            expected = Path(self.executable)
            assert expected.is_file() and expected.resolve().is_relative_to(self.package_root), (
                "Desktop executable must remain inside its installed MSIX package"
            )
            deadline = time.monotonic() + timeout
            while True:
                report.update(
                    stage="launcher",
                    owned_observed=False,
                    visible_observed=False,
                    owned_count=0,
                    visible_count=0,
                    visible_owned_count=0,
                    image_found_count=0,
                )
                assert self.proc.poll() is None, (
                    "Public Desktop launcher exited before GUI discovery"
                )
                count("attempt_count", report["attempt_count"] + 1)
                report["stage"] = "owned"
                owned = set(_job_process_ids(self.job))
                report["owned_observed"] = True
                count("owned_count", len(owned), 256)
                report["stage"] = "visible"
                visible = _visible_window_process_ids()
                report["visible_observed"] = True
                count("visible_count", len(visible))
                candidates = owned & visible
                count("visible_owned_count", len(candidates), 256)
                images = {}
                report["image_found_count"] = 0
                for candidate in sorted(candidates):
                    report["stage"] = "image"
                    count("image_query_count", report["image_query_count"] + 1)
                    image = _process_image(candidate)
                    if image is None:
                        count("missing_image_count", report["missing_image_count"] + 1)
                    else:
                        images[candidate] = image
                        count("image_found_count", len(images), 256)
                report["stage"] = "selection"
                selected = _select_gui_pid(images, visible, expected)
                if selected is not None:
                    report.update(success=True, stage="return", error_kind="none")
                    return selected
                report["stage"] = "wait"
                assert time.monotonic() < deadline, (
                    "Public launcher never produced one owned Desktop GUI"
                )
                time.sleep(0.25)
        except OSError as error:
            code = getattr(error, "winerror", None)
            if type(code) is int and -(2**31) <= code <= 2**32 - 1:
                report.update(winerror_present=True, winerror=code)
            report["error_kind"] = (
                "access_denied" if isinstance(error, PermissionError) or code == 5 else "io_error"
            )
            raise
        except AssertionError:
            report["error_kind"] = "assertion"
            raise
        finally:
            if report["stage"] == "image" and not report["success"]:
                report.update(
                    image_query_failed=True,
                    failed_candidate_owned=candidate in owned,
                    failed_candidate_visible=candidate in visible,
                )
            self.gui_discovery = dict(report)
            if session := getattr(self, "session", None):
                with suppress(OSError):
                    session.record(f"{getattr(self, 'name', 'desktop')}-gui-discovery.json", report)

    def adapter_process_ids(self) -> set[int]:
        from .macos_app import codex_adapter_file_diagnostics

        assert self.job is not None, "Adapter discovery requires an owned Windows job"
        evidence = codex_adapter_file_diagnostics(self.session.home)
        self.session.record(f"{self.name}-adapter-diagnostics.json", evidence)
        assert not evidence["read_errors"] and not evidence["truncated"], (
            "Desktop adapter records are incomplete"
        )
        owned = set(_job_process_ids(self.job))
        found = {
            process["pid"]
            for process in evidence["processes"]
            if process["pid"] in owned
            and any(
                row.get("event") == "dispatch" and row.get("mode") == "session"
                for row in process["records"]
            )
        }
        assert found, "No owned Desktop adapter session was observed"
        return found

    def __exit__(self, *exc):
        if getattr(self, "launcher", []):
            from .macos_app import codex_adapter_file_diagnostics

            with suppress(OSError, ValueError):
                self.session.record(
                    f"{self.name}-adapter-diagnostics.json",
                    codex_adapter_file_diagnostics(self.session.home),
                )
        try:
            self.uia("screenshot", str(self.session.artifacts / f"{self.name}.png"))
        except (AssertionError, subprocess.SubprocessError) as error:
            self.session.record(f"{self.name}-screenshot-error.json", {"error": str(error)})
        finally:
            try:
                self.uia_process.close()
            finally:
                try:
                    stop_process(self.proc)
                finally:
                    if self.job:
                        self.job.close()
            self.reader.join(timeout=5)
            self.session.record(
                f"{self.name}-uia-stderr.json",
                {"stderr": _redact_app_log(self.session, self.uia_process.stderr_output)},
            )
            self.session.record(f"{self.name}-uia-timings.json", self.timings)
            self.session.record(f"{self.name}-setup-events.json", self.setup_events)
            self.session.record(
                f"{self.name}-restart-experiment.json",
                _restart_experiment_summary(self.timings, self.setup_events),
            )
            log = _redact_app_log(self.session, self.log.read_text(errors="replace"))
            self.session.record(
                f"{self.name}-log.json",
                {
                    "log": log,
                    "mcp_and_setup": "\n".join(
                        line
                        for line in log.splitlines()
                        if "mcp" in line.lower() or "sandbox" in line.lower()
                    )[-20000:],
                },
            )
            assert not self.reader.is_alive(), "Desktop log capture did not finish"
            self.proc.stdout.close()

    def uia(self, command: str, *args: str) -> str:
        assert self.proc.poll() is None, f"{self.name} exited with {self.proc.returncode}"
        started = time.monotonic()
        started_at = datetime.now(UTC).isoformat(timespec="milliseconds")
        output = ""
        try:
            output = self.uia_process.request(command, *args)
            return output
        except subprocess.TimeoutExpired as error:
            diagnostic = error.stderr or ""
            if isinstance(diagnostic, bytes):
                diagnostic = diagnostic.decode("utf-8", errors="replace")
            try:
                self.session.record(
                    f"{self.name}-uia-{command}-timeout.json",
                    {"command": command, "stderr": self.session.redact(diagnostic[-2000:])},
                )
            except OSError as evidence_error:
                error.add_note(
                    f"Could not record UI Automation timeout evidence: {type(evidence_error).__name__}"
                )
            raise
        finally:
            timing = {
                "action": command,
                "started_at": started_at,
                "ended_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
                "seconds": time.monotonic() - started,
            }
            timing.update(self.uia_process.last_metrics)
            if self.uia_process.last_diagnostics:
                timing["diagnostics"] = self.uia_process.last_diagnostics
            if command in ("click", "wait") and output.isdigit():
                timing["polls"] = int(output)
            self.timings.append(timing)

    def mark_setup_phase(self, phase: str) -> None:
        self.timings.append(
            {
                "action": "setup-phase",
                "phase": phase,
                "started_at": datetime.now(UTC).isoformat(timespec="milliseconds"),
            }
        )

    def wait_for_setup_restart(self, deadline: float) -> None:
        # The app can start setup itself before any click, so every event since launch counts.
        checkpoint = 0
        phase = 0
        with self.setup_condition:
            while True:
                for event in self.setup_events[checkpoint:]:
                    kind = event.get("event")
                    if kind == "setupStart" and event.get("error_code") == "null":
                        phase = 1
                    elif kind == "stop_process" and phase:
                        phase = 1
                    elif kind == "start_process" and phase:
                        phase = 2
                    elif kind == "connected" and phase == 2:
                        phase = 3
                    elif kind == "model/list" and phase == 3:
                        self.mark_setup_phase("restart-experiment-gate-open")
                        return
                checkpoint = len(self.setup_events)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(
                        "The post-setup restart did not reach connected model discovery"
                    )
                self.setup_condition.wait(remaining)

    def wait_for_runtime_install(self, deadline: float) -> None:
        checkpoint = 0
        with self.setup_condition:
            while True:
                for event in self.setup_events[checkpoint:]:
                    if event.get("event") == "primary-runtime-install-outcome":
                        outcome = event["outcome"]
                        assert outcome == "installed", (
                            f"First-launch runtime install outcome: {outcome}"
                        )
                        self.mark_setup_phase("runtime-install-complete")
                        return
                checkpoint = len(self.setup_events)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError("The app never finished its first-launch runtime install")
                self.setup_condition.wait(remaining)

    def read_tree(self) -> list[list[str]]:
        """Each element's control type, name and value."""
        try:
            output = self.uia("tree")
            if (
                output
                and os.environ.get("UG_UIA_BASELINE_SAMPLE") == "1"
                and not self.baseline_sampled
            ):
                self.baseline_sampled = True
                started = time.monotonic()
                try:
                    result = subprocess.run(
                        [
                            str(self.powershell),
                            "-NoProfile",
                            "-NonInteractive",
                            "-STA",
                            "-File",
                            str(UIA_CLIENT),
                            "tree",
                            str(getattr(self, "gui_pid", self.proc.pid)),
                        ],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        timeout=60,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                    code = result.returncode
                except (OSError, subprocess.TimeoutExpired):
                    code = "unavailable"
                self.timings.append(
                    {
                        "action": "legacy_tree_sample",
                        "seconds": time.monotonic() - started,
                        "returncode": code,
                    }
                )
            return [line.split("\t") for line in output.splitlines()]
        except AssertionError as error:
            # The app has no window yet while it starts.
            if "has no window" not in str(error):
                raise
            return []

    def _control_action(
        self, action: str, control: str, name: str | None, timeout: float, *extra: str
    ) -> None:
        try:
            self.uia(action, control, name or "", f"{timeout:g}", *extra)
        except AssertionError as error:
            try:
                self.session.record(
                    f"{self.name}-tree.json",
                    {"waiting_for": [control, name], "tree": self.read_tree()},
                )
            except (AssertionError, OSError) as evidence_error:
                error.add_note(f"Could not record the accessibility tree: {evidence_error}")
            raise

    def wait_for(
        self, control: str, name: str | None, timeout: float = STEP_TIMEOUT
    ) -> list[list[str]]:
        """Wait for a ``control`` element named ``name`` (any name if None)."""
        self._control_action("wait", control, name, timeout)
        tree = self.read_tree()
        if not any(row[0] == control and name in (None, *row[1:]) for row in tree):
            self.session.record(
                f"{self.name}-tree.json", {"waiting_for": [control, name], "tree": tree}
            )
            raise AssertionError(f"{self.name} target disappeared before tree capture")
        return tree

    def click(
        self,
        control: str,
        name: str | None,
        timeout: float = STEP_TIMEOUT,
        *,
        trace_picker: bool = False,
    ) -> None:
        """Activate the first enabled ``control`` element named ``name`` (any name if None)."""
        self._control_action("click", control, name, timeout, *(["picker"] if trace_picker else []))

    def type_line(self, text: str, *, submit: bool = True) -> None:
        """Type with real keystrokes, optionally pressing Enter."""
        self.uia("type", text, "enter" if submit else "")
