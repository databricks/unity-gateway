"""Capture bounded native test process metadata when a command times out."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from itertools import islice
from pathlib import Path
from typing import NamedTuple


class _ProcessSnapshot(NamedTuple):
    processes: list[dict] | None
    truncated: bool | None


def _process_snapshot(pid: int) -> _ProcessSnapshot:
    processes = []
    pending = [pid]
    seen = set()
    truncated = False
    deadline = time.monotonic() + 0.2
    # Caps keep the walk bounded so the kill is never delayed by a deep process tree;
    # truncation flags tell the reader the snapshot is partial.
    while pending and len(seen) < 32 and time.monotonic() < deadline:
        current = pending.pop(0)
        if current in seen:
            continue
        seen.add(current)
        proc = Path(f"/proc/{current}")
        try:
            fields = (proc / "stat").read_text().rpartition(")")[2].split()
            processes.append(
                {
                    "pid": current,
                    "parent_pid": int(fields[1]),
                    "state": fields[0],
                    "cpu_ticks": int(fields[11]) + int(fields[12]),
                }
            )
            for index, task in enumerate(islice((proc / "task").iterdir(), 65)):
                if index == 64 or time.monotonic() >= deadline:
                    truncated = True
                    break
                try:
                    children = (task / "children").read_text().split()
                    truncated |= len(children) > 32
                    pending.extend(int(child) for child in children[:32] if child.isdecimal())
                except OSError:
                    continue
        except (OSError, IndexError, ValueError):
            continue
    if not processes:
        # No procfs (macOS) or the root vanished: report an absent snapshot rather
        # than one that looks complete but empty.
        return _ProcessSnapshot(None, None)
    return _ProcessSnapshot(processes, truncated or bool(pending))


def _safe_env(name: str, pattern: str) -> str | None:
    value = os.environ.get(name, "")
    return value if re.fullmatch(pattern, value) else None


def run_native_mod_command(
    args: list[str], *, command: str, test_name: str, timeout: float, diagnostics_dir: Path | None
) -> subprocess.CompletedProcess:
    # Always take the Popen path so local runs see the same timeout kill behavior CI does.
    started = time.time()
    started_monotonic = time.monotonic()
    with subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            observed = time.time()
            elapsed = time.monotonic() - started_monotonic
            try:
                affinity = sorted(os.sched_getaffinity(0))
            except (AttributeError, OSError):
                affinity = None
            snapshot, truncated = None, None
            if diagnostics_dir is not None:
                try:
                    snapshot, truncated = _process_snapshot(process.pid)
                except Exception:
                    pass
            process.kill()
            if os.name == "nt":
                # Windows raises TimeoutExpired without the drained output; collect it
                # the way subprocess.run does so callers still see it.
                exc.stdout, exc.stderr = process.communicate()
            else:
                process.wait()
            try:
                run_id = _safe_env("GITHUB_RUN_ID", r"\d{1,20}")
                repository = _safe_env("GITHUB_REPOSITORY", r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
                payload = {
                    "event": "timeout",
                    "started_at": started,
                    "observed_at": observed,
                    "run_id": run_id,
                    "run_url": (
                        f"https://github.com/{repository}/actions/runs/{run_id}"
                        if repository and run_id
                        else None
                    ),
                    "run_attempt": _safe_env("GITHUB_RUN_ATTEMPT", r"\d{1,10}"),
                    "job": _safe_env("GITHUB_JOB", r"[A-Za-z0-9_-]{1,100}"),
                    "commit": _safe_env("GITHUB_SHA", r"[0-9a-f]{40}"),
                    "native_version": _safe_env("UCODE_TEST_CLAUDE_VERSION", r"[0-9.]{1,32}"),
                    "command": command,
                    "test_file": test_name,
                    "elapsed_seconds": elapsed,
                    "worker": _safe_env("PYTEST_XDIST_WORKER", r"gw\d{1,5}"),
                    "worker_count": _safe_env("PYTEST_XDIST_WORKER_COUNT", r"\d{1,5}"),
                    "cpu_count": os.cpu_count(),
                    "affinity": affinity,
                    "pid": process.pid,
                    "procfs_available": Path("/proc/self/stat").exists(),
                    "processes": snapshot,
                    "process_snapshot_truncated": truncated,
                    "cpu_ticks_per_second": os.sysconf("SC_CLK_TCK")
                    if hasattr(os, "sysconf")
                    else None,
                }
                if diagnostics_dir is None:
                    print(json.dumps(payload))
                else:
                    diagnostics_dir.mkdir(parents=True, exist_ok=True)
                    target = diagnostics_dir / f"timeout-{process.pid}-{time.time_ns()}.json"
                    target.write_text(json.dumps(payload), encoding="utf-8")
            except Exception as error:
                print(f"Native mod timeout diagnostics unavailable: {type(error).__name__}")
            raise
        except BaseException:
            process.kill()
            process.wait()
            raise
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
