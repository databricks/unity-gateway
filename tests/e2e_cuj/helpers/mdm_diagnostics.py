"""Bounded account-setup evidence for the disposable Linux MDM runner."""

import os
import platform
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path


def _account_processes() -> tuple[list[dict], bool]:
    processes = []
    deadline = time.monotonic() + 1
    # Read only kernel metadata; ps may inspect a stuck process's memory and never exit.
    for count, path in enumerate(Path("/proc").iterdir()):
        if count >= 4096 or len(processes) >= 50 or time.monotonic() > deadline:
            return processes, True
        if not path.name.isdecimal():
            continue
        try:
            name = (path / "comm").read_text().strip()
            if name not in {"sudo", "useradd", "userdel", "groupadd", "groupdel", "sss_cache"}:
                continue
            fields = (path / "stat").read_text().rsplit(") ", 1)[1].split()
            process = {
                "pid": int(path.name),
                "ppid": int(fields[1]),
                "uid": path.stat().st_uid,
                "state": fields[0],
                "command_name": name,
            }
            try:
                process["wait_channel"] = (path / "wchan").read_text().strip()
            except OSError:
                process["wait_channel"] = "unavailable"
            processes.append(process)
        except (OSError, ValueError, IndexError):
            continue  # Processes can exit between kernel metadata reads.
    return processes, False


def _local_account_identity(user: str, passwd_text: str) -> dict | None:
    for line in passwd_text.splitlines():
        fields = line.split(":")
        if len(fields) == 7 and fields[0] == user:
            return {"uid": int(fields[2]), "gid": int(fields[3]), "home": fields[5]}
    return None


def _account_snapshot(user: str, home: Path) -> dict:
    snapshot = {"identity": None, "paths": {}}
    try:
        # useradd creates a local account; avoid NSS, which may be the stalled service.
        snapshot["identity"] = _local_account_identity(user, Path("/etc/passwd").read_text())
    except (OSError, ValueError) as error:
        snapshot["identity_error"] = type(error).__name__
    paths = snapshot["paths"]
    for path in (
        home.parent,
        home,
        Path("/etc/.pwd.lock"),
        Path("/etc/passwd.lock"),
        Path("/etc/shadow.lock"),
        Path("/etc/group.lock"),
        Path("/etc/gshadow.lock"),
    ):
        try:
            info = path.lstat()
            paths[str(path)] = {"uid": info.st_uid, "gid": info.st_gid, "mode": oct(info.st_mode)}
        except OSError as error:
            paths[str(path)] = {"errno": error.errno}
    try:
        # Never collect argv, environments, account database contents or command stdout/stderr.
        snapshot["processes"], snapshot["process_snapshot_truncated"] = _account_processes()
    except OSError as error:
        snapshot["process_error"] = type(error).__name__
    return snapshot


def run_account_command(
    session, phase: str, user: str, home: Path, command, *, timeout, check=True
):
    """Observe privileged setup/cleanup without replacing its result or exception."""
    started = time.monotonic()

    def record(event, outcome, returncode=None):
        try:
            value = {
                "phase": phase,
                "event": event,
                "outcome": outcome,
                "returncode": returncode,
                "timeout_seconds": timeout,
                "timestamp": datetime.now(UTC).isoformat(),
                "elapsed_seconds": time.monotonic() - started,
                "python_version": platform.python_version(),
                "kernel": platform.release(),
                "ci": {
                    key: os.environ.get(key) or "unavailable"
                    for key in (
                        "GITHUB_RUN_ID",
                        "GITHUB_RUN_ATTEMPT",
                        "GITHUB_JOB",
                        "GITHUB_SHA",
                        "UG_REF",
                    )
                },
            }
            try:
                value.update(_account_snapshot(user, home))
            except Exception as error:
                value["snapshot_error"] = type(error).__name__
            session.record(f"account-{phase}-{event}.json", value)
        except Exception:
            # UserSession.record already reports storage failures, including broken stdout.
            pass

    record("start", "started")
    outcome, returncode = "completed", None
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, timeout=timeout, check=check)
        returncode = result.returncode
        return result
    except BaseException as error:
        outcome = type(error).__name__
        if isinstance(error, subprocess.CalledProcessError):
            returncode = error.returncode
        raise
    finally:
        record("finish", outcome, returncode)
