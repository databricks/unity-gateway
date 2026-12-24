"""Bounded account-setup evidence for the disposable Linux MDM runner."""

import os
import platform
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path


def _account_snapshot(user: str, home: Path) -> dict:
    import pwd

    try:
        account = pwd.getpwnam(user)
        identity = {"uid": account.pw_uid, "gid": account.pw_gid, "home": account.pw_dir}
    except KeyError:
        identity = None
    paths = {}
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
    ps = shutil.which("ps")
    processes, ps_status = [], "unavailable"
    if ps:
        # A stuck (D-state) process can hang ps; keep the identity and path evidence regardless.
        try:
            result = subprocess.run(
                [
                    ps,
                    "-C",
                    "sudo,useradd,userdel,groupadd,groupdel,sss_cache",
                    "-o",
                    "pid=,ppid=,uid=,stat=,wchan:32=,comm=",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
                env={"PATH": os.defpath, "LC_ALL": "C"},
            )
            processes = [line.split() for line in result.stdout.splitlines()[:50]]
            ps_status = result.returncode
        except (OSError, subprocess.SubprocessError) as error:
            ps_status = type(error).__name__
    return {
        "identity": identity,
        "paths": paths,
        # Never collect argv, environments, account database contents or command stdout/stderr.
        "process_columns": ["pid", "ppid", "uid", "state", "wait_channel", "command_name"],
        "processes": processes,
        "ps_returncode": ps_status,
    }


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
                    )
                },
            }
            try:
                value.update(_account_snapshot(user, home))
            except Exception as error:
                value["snapshot_error"] = type(error).__name__
            session.record(f"account-{phase}-{event}.json", value)
        except Exception as error:
            print(f"MDM account evidence unavailable ({type(error).__name__})", flush=True)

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
