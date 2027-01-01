"""Retain unit diagnostics before waiting for, or cleaning up, test processes."""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

from ucode.config_io import atomic_write_json, atomic_write_text
from ucode.os_compatibility import subprocess_cross_os
from ucode.os_compatibility.file_io_cross_os import open_binary_read_shared
from ucode.os_compatibility.system_cross_os import windows_system32_dir

ROOT = Path(__file__).resolve().parent.parent
MAX_BYTES = 8 * 1024 * 1024
MAX_ROWS = 8192
MAX_ROW_BYTES = 4096
MIN_EXIT_CODE = -(2**31)
MAX_EXIT_CODE = 2**32 - 1
TERMINAL = {"exited", "expired", "failed"}
EVENTS = {
    "session_start",
    "collection_finish",
    "worker_ready",
    "worker_collection",
    "first_test_start",
    "first_test_finish",
    "test_start",
    "test_phase",
    "test_end",
    "session_finish",
    "test_tracking_unavailable",
}
INTEGER_FIELDS = {
    "monotonic_ns",
    "collected",
    "test_id",
    "started_events",
    "finished_events",
    "last_test_finished_ns",
    "worker_ready",
    "worker_ready_dropped",
    "worker_collections",
    "worker_collections_dropped",
    "active_test_count",
    "recorded_test_events",
}
PATTERNS = {
    "at": r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:\+00:00|Z)",
    "run_id": r"\d{1,20}",
    "run_attempt": r"\d{1,10}",
    "job": r"[A-Za-z0-9_-]{1,100}",
    "commit": r"[A-Fa-f0-9]{40}",
    "shard": r"\d{1,5}/\d{1,5}",
    "worker": r"gw\d{1,4}",
    "run_url": r"https://github\.com/[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}/actions/runs/\d{1,20}",
    "python_version": r"\d{1,3}(?:\.\d{1,4}){1,3}(?:(?:a|b|rc|\.dev)\d{1,5})?",
    "pytest_version": r"\d{1,3}(?:\.\d{1,4}){1,3}(?:(?:a|b|rc|\.dev)\d{1,5})?",
}
ENUMS = {
    "event": EVENTS,
    "platform": {"win32", "linux", "darwin"},
    "phase": {"setup", "call", "teardown"},
    "reported_phase": {"setup", "call", "teardown"},
    "reported_outcome": {"passed", "failed", "skipped", "other"},
    "reason": {"event_limit", "active_limit", "planned_limit"},
    "completion_source": {"teardown_report", "logfinish"},
}
NULLABLE = {
    "run_id",
    "run_attempt",
    "job",
    "commit",
    "shard",
    "run_url",
    "job_url",
    "last_test_finished_ns",
    "active_test_count",
    "worker",
}


def process_identity(pid: int) -> dict | None:
    if os.name != "nt":
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            return None if fields[0] == "Z" else {"pid": pid, "created": fields[19]}
        except (FileNotFoundError, ProcessLookupError):
            return None
        except IndexError as exc:
            raise ValueError("Invalid process identity") from exc
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:
            return None
        raise OSError("Process identity could not be opened")
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise OSError("Process exit status could not be queried")
        if code.value != 259:
            return None
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            if kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != 259:
                return None
            raise OSError("Process creation identity could not be queried")
        return {
            "pid": pid,
            "created": str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime),
        }
    finally:
        kernel.CloseHandle(handle)


def read_bytes(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("Invalid diagnostics file")
    with open_binary_read_shared(path) as stream:
        return stream.read(limit + 1)


def read_state(directory: Path) -> dict:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Invalid private directory")
    data = read_bytes(directory / "state.json", 4096)
    if len(data) > 4096:
        raise ValueError("Invalid state size")
    state = json.loads(data)
    if not isinstance(state, dict) or set(state) != {
        "version",
        "phase",
        "deadline",
        "worker",
        "child",
        "exit_code",
    }:
        raise ValueError("Invalid state fields")
    if (
        type(state["version"]) is not int
        or state["version"] != 1
        or not isinstance(state["phase"], str)
        or state["phase"] not in TERMINAL | {"launching", "starting", "running"}
    ):
        raise ValueError("Invalid state")
    if type(state["deadline"]) not in (int, float) or not math.isfinite(state["deadline"]):
        raise ValueError("Invalid deadline")
    for key in ("worker", "child"):
        identity = state[key]
        if identity is not None and (
            not isinstance(identity, dict)
            or set(identity) != {"pid", "created"}
            or type(identity["pid"]) is not int
            or identity["pid"] <= 0
            or not isinstance(identity["created"], str)
            or not re.fullmatch(r"\d{1,30}", identity["created"])
        ):
            raise ValueError("Invalid process identity")
    code = state["exit_code"]
    if code is not None and not valid_exit_code(code):
        raise ValueError("Invalid exit status")
    if (state["phase"] in TERMINAL) != (code is not None):
        raise ValueError("Missing terminal status")
    return state


def valid_exit_code(value: object) -> bool:
    return type(value) is int and MIN_EXIT_CODE <= value <= MAX_EXIT_CODE


def launch(directory: Path, command: list[str], deadline: float):
    directory.mkdir(mode=0o700, parents=True)
    state = {
        "version": 1,
        "phase": "launching",
        "deadline": min(deadline, time.time() + 480),
        "worker": None,
        "child": None,
        "exit_code": None,
    }
    if state["deadline"] <= time.time():
        state.update(phase="expired", exit_code=124)
    atomic_write_json(directory / "state.json", state)
    if state["phase"] == "expired":
        return None
    atomic_write_text(directory / "stdout.log", "")
    atomic_write_text(directory / "stderr.log", "")
    with (
        (directory / "stdout.log").open("ab") as stdout,
        (directory / "stderr.log").open("ab") as stderr,
    ):
        return subprocess_cross_os.popen(
            [
                sys.executable,
                str(Path(__file__).absolute()),
                "worker",
                "--directory",
                str(directory),
                "--",
                *command,
            ],
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            start_new_session=os.name != "nt",
            creationflags=(subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
            if os.name == "nt"
            else 0,
        )


def worker(directory: Path, command: list[str]) -> int:
    state = read_state(directory)
    try:
        state.update(phase="starting", worker=process_identity(os.getpid()))
        atomic_write_json(directory / "state.json", state)
        remaining = state["deadline"] - time.time()
        if remaining <= 0:
            state.update(phase="expired", exit_code=124)
        else:
            child = subprocess_cross_os.popen(
                command,
                stdin=subprocess.DEVNULL,
                start_new_session=os.name != "nt",
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            )
            state.update(phase="running", child=process_identity(child.pid))
            atomic_write_json(directory / "state.json", state)
            try:
                code = child.wait(timeout=max(0, state["deadline"] - time.time()))
                if time.time() > state["deadline"]:
                    state.update(phase="expired", exit_code=124)
                else:
                    state.update(phase="exited", exit_code=code)
            except subprocess.TimeoutExpired:
                state.update(phase="expired", exit_code=124)
    except (OSError, RuntimeError, ValueError):
        state.update(phase="failed", exit_code=1)
    atomic_write_json(directory / "state.json", state)
    return 0


def wait_status(directory: Path, *, until: float | None = None) -> int | None:
    while True:
        state = read_state(directory)
        if state["phase"] in TERMINAL:
            if until is None:
                atomic_write_json(directory / "gate.json", {"exit_code": state["exit_code"]})
            return state["exit_code"]
        if time.time() >= state["deadline"]:
            if until is None:
                atomic_write_json(directory / "gate.json", {"exit_code": 124})
            return 124
        if until is not None and time.time() >= until:
            return None
        time.sleep(min(0.1, max(0, state["deadline"] - time.time())))


def source_file(value: object) -> bool:
    if not isinstance(value, str) or not re.fullmatch(
        r"tests/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.py", value
    ):
        return False
    path = ROOT / value
    return path.is_file() and path.resolve().is_relative_to(ROOT / "tests")


def valid_lifecycle(row: object) -> bool:
    if not isinstance(row, dict) or not {"event", "at", "monotonic_ns"} <= row.keys():
        return False
    for key, value in row.items():
        if value is None and key in NULLABLE:
            continue
        if key in INTEGER_FIELDS:
            valid = type(value) is int and 0 <= value < 2**63
        elif key == "exit_code":
            valid = valid_exit_code(value)
        elif key in {"name_available", "test_tracking_unavailable"}:
            valid = type(value) is bool
        elif key in ENUMS:
            valid = isinstance(value, str) and value in ENUMS[key]
        elif key in PATTERNS:
            valid = isinstance(value, str) and re.fullmatch(PATTERNS[key], value) is not None
        elif key == "test_name":
            valid = (
                isinstance(value, str)
                and len(value) <= 500
                and re.fullmatch(r"[^:]+(?:::[A-Za-z_][A-Za-z0-9_]*)+", value) is not None
                and source_file(value.split("::", 1)[0])
            )
        else:
            valid = False
        if not valid:
            return False
    return True


def snapshot(directory: Path, destination: Path) -> dict:
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = {
        "version": 1,
        "phase": "unavailable",
        "exit_code": None,
        "lifecycle_missing": False,
        "partial_line": False,
        "invalid_rows": 0,
        "capped": False,
        "rows": 0,
        "tracking_unavailable": False,
        "producer_capped": False,
        "report_available": False,
        "report_missing": False,
        "report_invalid": False,
        "report_capped": False,
        "gate_exit_code": None,
        "gate_invalid": False,
    }
    try:
        state = read_state(directory)
        metadata.update(phase=state["phase"], exit_code=state["exit_code"])
    except (OSError, ValueError):
        pass
    try:
        gate = json.loads(read_bytes(directory / "gate.json", 128))
        if (
            not isinstance(gate, dict)
            or set(gate) != {"exit_code"}
            or not valid_exit_code(gate["exit_code"])
        ):
            raise ValueError("Invalid gate result")
        metadata["gate_exit_code"] = gate["exit_code"]
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        metadata["gate_invalid"] = True
    rows = []
    try:
        data = read_bytes(directory.parent / "unit-lifecycle.jsonl", MAX_BYTES)
        metadata["capped"] = len(data) > MAX_BYTES
        data = data[:MAX_BYTES]
        metadata["partial_line"] = bool(data) and not data.endswith(b"\n")
        lines = data.splitlines(keepends=True)
        for line in lines:
            if not line.endswith(b"\n"):
                break
            if len(rows) >= MAX_ROWS:
                metadata["capped"] = True
                break
            try:
                if len(line) > MAX_ROW_BYTES:
                    metadata["capped"] = True
                    raise ValueError("Invalid row size")
                row = json.loads(line)
                if not valid_lifecycle(row):
                    raise ValueError("Invalid row")
            except (ValueError, UnicodeError):
                metadata["invalid_rows"] += 1
                break
            rows.append(row)
            metadata["tracking_unavailable"] |= (
                row["event"] == "test_tracking_unavailable"
                or row.get("test_tracking_unavailable") is True
            )
            metadata["producer_capped"] |= (
                row["event"] == "test_tracking_unavailable"
                or row.get("worker_ready_dropped", 0) > 0
                or row.get("worker_collections_dropped", 0) > 0
            )
    except (OSError, ValueError):
        metadata["lifecycle_missing"] = True
    metadata["rows"] = len(rows)
    atomic_write_text(
        destination / "unit-lifecycle.jsonl", "".join(json.dumps(row) + "\n" for row in rows)
    )
    try:
        raw = read_bytes(directory.parent / "shard-report.json", MAX_BYTES)
        if len(raw) > MAX_BYTES:
            metadata["report_capped"] = True
            raise ValueError("Invalid report size")
        report = json.loads(raw)
        collected = report["collected"]
        if not isinstance(collected, dict) or any(
            not source_file(name) or type(count) is not int or not 0 <= count <= 1_000_000
            for name, count in collected.items()
        ):
            raise ValueError("Invalid source counts")
        selected = report["selected"]
        if type(selected) is not int or not 0 <= selected <= 1_000_000:
            raise ValueError("Invalid selected count")
        metadata.update(report_available=True, collected=collected, selected=selected)
    except OSError:
        metadata["report_missing"] = True
    except (ValueError, KeyError, TypeError):
        metadata["report_invalid"] = True
    atomic_write_json(destination / "snapshot.json", metadata)
    return metadata


def _cleanup_failure(target: str | None, reason: str) -> None:
    if target not in {None, "child", "worker"} or reason not in {
        "identity_query_indeterminate",
        "identity_mismatch",
        "taskkill_still_live",
        "taskkill_timeout",
        "process_group_mismatch",
        "exception_os_error",
        "exception_value_error",
        "exception_key_error",
    }:
        return
    label = "" if target is None else f" target={target}"
    try:
        # A buffered shutdown flush can replace the original exit status on a closed stdout.
        os.write(
            1, f"::error title=Unit shard cleanup::unit_cleanup{label} reason={reason}\n".encode()
        )
    except (OSError, ValueError):
        pass


def cleanup(directory: Path) -> int:
    state = read_state(directory)
    failed = False
    for key in ("child", "worker"):
        identity = state[key]
        if identity is None:
            continue
        try:
            current = process_identity(identity["pid"])
        except (OSError, ValueError):
            failed = True
            _cleanup_failure(key, "identity_query_indeterminate")
            continue
        if current is None:
            continue
        if current != identity:
            failed = True
            _cleanup_failure(key, "identity_mismatch")
            continue
        if os.name == "nt":
            process = subprocess_cross_os.popen(
                [
                    str(windows_system32_dir() / "taskkill.exe"),
                    "/PID",
                    str(identity["pid"]),
                    "/T",
                    "/F",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                if process.wait(timeout=10) != 0:
                    try:
                        still_live = process_identity(identity["pid"]) is not None
                        failed |= still_live
                        if still_live:
                            _cleanup_failure(key, "taskkill_still_live")
                    except (OSError, ValueError):
                        failed = True
                        _cleanup_failure(key, "identity_query_indeterminate")
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
                failed = True
                _cleanup_failure(key, "taskkill_timeout")
        else:
            try:
                if os.getpgid(identity["pid"]) != identity["pid"]:
                    failed = True
                    _cleanup_failure(key, "process_group_mismatch")
                    continue
                os.killpg(identity["pid"], signal.SIGKILL)
            except ProcessLookupError:
                pass
    return int(failed)


def replay(directory: Path) -> None:
    gate = json.loads(read_bytes(directory / "gate.json", 128))
    if gate == {"exit_code": 124}:
        print("::error::Unit shard exceeded its diagnostics deadline.", flush=True)
    for name, stream in (("stdout.log", sys.stdout.buffer), ("stderr.log", sys.stderr.buffer)):
        path = directory / name
        if path.is_symlink() or (path.exists() and not stat.S_ISREG(path.stat().st_mode)):
            raise ValueError("Invalid output file")
        if path.exists():
            with path.open("rb") as source:
                remaining = path.stat().st_size
                while remaining and (block := source.read(min(65536, remaining))):
                    stream.write(block)
                    remaining -= len(block)
            stream.flush()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("launch", "worker", "wait", "snapshot", "cleanup", "replay")
    )
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--destination", type=Path)
    options, command = parser.parse_known_args()
    if command[:1] == ["--"]:
        command = command[1:]
    directory = options.directory.absolute()
    try:
        if options.action == "worker":
            return worker(directory, command)
        if options.action == "launch":
            launch(
                directory,
                [sys.executable, "-m", "pytest", *command],
                float(os.environ["UG_UNIT_DEADLINE"]),
            )
            wait_status(directory, until=time.time() + 60)
            snapshot(directory, directory.parent / "unit-checkpoint")
        elif options.action == "wait":
            result = wait_status(directory)
            assert result is not None
            return result
        elif options.action == "snapshot":
            if options.destination is None:
                raise ValueError("Missing destination")
            snapshot(directory, options.destination)
        elif options.action == "cleanup":
            return cleanup(directory)
        elif options.action == "replay":
            replay(directory)
    except (OSError, ValueError, KeyError) as error:
        if options.action == "cleanup":
            reason = (
                "exception_os_error"
                if isinstance(error, OSError)
                else "exception_value_error"
                if isinstance(error, ValueError)
                else "exception_key_error"
            )
            _cleanup_failure(None, reason)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
