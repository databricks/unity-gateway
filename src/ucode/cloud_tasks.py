"""One-shot task worker in the Sandbox. The submitting computer need not stay online."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from ucode import cloud_saved, tls
from ucode.cloud_terminal import redact, tmux_argv
from ucode.os_compatibility.subprocess_cross_os import run

TASK_ID = re.compile(r"task-[0-9a-f]{32}")
MAX_OUTPUT = 1024 * 1024


def folder(user: str) -> str:
    if (
        not isinstance(user, str)
        or not user
        or "/" in user
        or user in (".", "..")
        or not user.isprintable()
    ):
        raise ValueError("Invalid workspace user.")
    return f"/Users/{user}/.ug-cloud-tasks"


def result_path(user: str, task: str) -> str:
    if not TASK_ID.fullmatch(task):
        raise ValueError("Invalid task ID.")
    return f"{folder(user)}/{task}.json"


def _publish(client: Any, path: str, record: dict, *, overwrite: bool) -> None:
    from databricks.sdk.service.workspace import ImportFormat

    client.workspace.upload(
        path, json.dumps(record).encode(), format=ImportFormat.RAW, overwrite=overwrite
    )


def _execute(argv: list[str]) -> dict:
    # Neither agent gets an interactive terminal. Codex writes its final answer to stdout
    # and the transcript (including the original prompt) to stderr. Never upload stderr.
    with tempfile.TemporaryFile() as output:
        result = run(argv, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL)
        output.seek(0)
        data = output.read(MAX_OUTPUT + 1)
    # Redaction and UTF-8 replacement can expand a short value. Bound the saved text too.
    clean = redact(data[:MAX_OUTPUT].decode("utf-8", errors="replace")).encode("utf-8")
    return {
        "state": "completed" if result.returncode == 0 else "failed",
        "exit_code": result.returncode,
        "output": clean[:MAX_OUTPUT].decode("utf-8", errors="ignore"),
        "truncated": len(data) > MAX_OUTPUT or len(clean) > MAX_OUTPUT,
    }


def _cleanup(client: Any, task: str, sid: str, created: str) -> None:
    # Only a dedicated, temporary Sandbox for this exact submission can self-delete.
    # Never take a deletion target from a result file or a user-supplied --id.
    if not created or sid != f"ug-cloud-{task}":
        return
    endpoint = f"/api/2.0/sandboxes/{sid}"
    row = client.api_client.do("GET", endpoint)
    if (
        row.get("name") == f"sandboxes/{sid}"
        and row.get("create_time") == created
        and row.get("spec", {}).get("storage", {}).get("persistence_enabled") is False
    ):
        client.api_client.do("DELETE", endpoint)


def _worker(directory: Path) -> None:
    request = directory / "request.json"
    data = json.loads(request.read_bytes())
    request.unlink()
    task, sid = data["task"], data["sandbox"]
    client = cloud_saved._workspace_client()
    user = client.current_user.me().user_name
    path = result_path(user, task)
    client.workspace.mkdirs(folder(user))
    record = {"task": task, "sandbox": sid, "agent": data["agent"], "state": "running"}
    _publish(client, path, record, overwrite=False)
    (directory / "ready").touch()
    try:
        argv = data["argv"]
        # A stock Sandbox starts with an empty project, outside a Git repository.
        # Never skip Codex's repository check in a reused or pre-populated directory.
        if data["agent"] == "codex" and data["empty_project"] and not any(Path.cwd().iterdir()):
            argv.insert(-1, "--skip-git-repo-check")
        record.update(_execute(argv))
    except Exception:
        record.update(state="failed", exit_code=1, output="Could not run the coding agent.")
    for delay in (0, 1, 3, 10):
        time.sleep(delay)
        try:
            _publish(client, path, record, overwrite=True)
            break
        except Exception:
            continue
    else:
        # Preserve the only copy. A failed upload must never trigger deletion.
        (directory / "result.json").write_text(json.dumps(record))
        return
    # Give even a very short task's submitting SSH connection time to receive the ID.
    if data["created"]:
        time.sleep(3)
        _cleanup(client, task, sid, data["created"])


def _worker_argv(directory: Path) -> list[str]:
    return [sys.executable, "-I", "-m", "ucode.cloud_tasks", "work", str(directory)]


def _submit(data: dict) -> None:
    task = data["task"]
    if not TASK_ID.fullmatch(task):
        raise ValueError("Invalid task ID.")
    root = Path.home() / ".ug-cloud" / "tasks"
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    directory = root / task
    directory.mkdir(mode=0o700)
    request = directory / "request.json"
    try:
        request.write_text(json.dumps(data))
        # A private tmux server keeps the worker alive after the SSH command exits.
        # Only the request path, never the prompt, appears in tmux's command line.
        run(
            [*tmux_argv(task), "new-session", "-d", "-s", "task", *_worker_argv(directory)],
            check=True,
            capture_output=True,
            timeout=10,
        )
        for _ in range(450):
            if (directory / "ready").exists():
                print(task, flush=True)
                return
            if (directory / "error").exists():
                raise RuntimeError("Cannot save the task. Check workspace home write access.")
            time.sleep(0.1)
        raise TimeoutError("Task startup could not be confirmed.")
    finally:
        request.unlink(missing_ok=True)


def main() -> int:
    tls.apply()
    if sys.argv[1] == "work":
        directory = Path(sys.argv[2])
        try:
            _worker(directory)
        except Exception:
            (directory / "error").touch()
            return 1
        return 0
    try:
        _submit(json.load(sys.stdin))
    except FileNotFoundError:
        print("Task submission needs tmux in the Sandbox image.", file=sys.stderr)
        return 1
    except TimeoutError:
        print("Task startup could not be confirmed.", file=sys.stderr)
        return 75
    except Exception:
        print("Could not start task. Check tmux and workspace home write access.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
