"""Read-only evidence for the pinned app's executable selection and child processes."""

import mmap
import re
import shlex
import subprocess
import time
from pathlib import Path

_EXECUTABLE_ENV = re.compile(rb"CODEX_[A-Z_]*(?:CLI|APP_SERVER)[A-Z_]*(?:PATH|EXECUTABLE)")


def bundled_executable_selection(bundle: Path, *, resources: Path | None = None) -> dict:
    resources = (bundle / "Contents/Resources" if resources is None else resources).resolve()
    if not resources.is_relative_to(bundle.resolve()):
        return {"sources": [], "resource_outside_bundle": True, "source_limit_reached": False}
    candidates = sorted(resources.glob("*.asar"))
    candidates.extend(sorted(resources.glob("*.js")))
    app = resources / "app"
    if app.is_dir() and app.resolve().is_relative_to(resources):
        candidates.extend(sorted(app.rglob("*.js"))[:16])
    sources = []
    for path in candidates[:16]:
        if not path.is_file() or not path.resolve().is_relative_to(resources):
            continue
        size = path.stat().st_size
        limit = min(size, 256 * 1024 * 1024)
        matches = []
        if size:
            with (
                path.open("rb") as stream,
                mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data,
            ):
                counts = {}
                for match in _EXECUTABLE_ENV.finditer(data, 0, limit):
                    name = match.group().decode("ascii")
                    counts[name] = counts.get(name, 0) + 1
                    if counts[name] > 4:
                        continue
                    context_after = 32 * 1024 if name == "CODEX_APP_RUNTIME_CLI_PATH" else 768
                    start = max(0, match.start() - 384)
                    end = min(limit, match.end() + context_after)
                    context = data[start:end].decode("utf-8", errors="replace")
                    matches.append({"variable": name, "offset": match.start(), "context": context})
                    if len(matches) == 16:
                        break
        sources.append(
            {
                "path": path.relative_to(resources).as_posix(),
                "bytes_scanned": limit,
                "truncated": size > limit or len(matches) == 16,
                "references": matches,
            }
        )
    return {"sources": sources, "source_limit_reached": len(candidates) > 16}


def process_handoff_metadata(
    root_pid: int, listing: str, commands: dict[int, str], bundle: Path
) -> dict:
    processes = {}
    for line in listing.splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
            processes[int(fields[0])] = (int(fields[1]), fields[2])
    selected, pending, seen = [], [root_pid], set()
    while pending and len(selected) < 64:
        pid = pending.pop(0)
        if pid in seen or pid not in processes:
            continue
        seen.add(pid)
        parent, executable = processes[pid]
        basename = Path(executable).name
        if pid == root_pid:
            kind = "gui"
        elif basename == "codex":
            kind = "native_cli"
        elif basename == "ug-codex-desktop":
            kind = "adapter"
        elif re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", basename, re.IGNORECASE):
            kind = "python"
        else:
            kind = "other"
        row = {
            "pid": pid,
            "parent_pid": parent,
            "kind": kind,
            "arguments_available": pid in commands,
        }
        resolved = Path(executable).resolve()
        if resolved.is_relative_to(bundle.resolve()):
            row["bundle_executable"] = resolved.relative_to(bundle.resolve()).as_posix()
        if pid in commands:
            try:
                args = shlex.split(commands[pid])
                row.update(
                    {
                        "arguments_parsed": True,
                        "argument_count": min(max(0, len(args) - 1), 256),
                        "app_server_position_with_executable": min(args.index("app-server"), 256)
                        if "app-server" in args
                        else -1,
                        "adapter_argument_present": any(
                            Path(value).name == "ug-codex-desktop" for value in args
                        ),
                        "known_config_flag": any(
                            value in {"-c", "--config"} or value.startswith("--config=")
                            for value in args
                        ),
                        "known_listen_flag": "--listen" in args,
                    }
                )
            except ValueError:
                row["arguments_parsed"] = False
        selected.append(row)
        pending.extend(sorted(child for child, (ppid, _) in processes.items() if ppid == pid))
    return {"root_found": root_pid in processes, "processes": selected, "truncated": bool(pending)}


def macos_process_handoff(root_pid: int, bundle: Path) -> dict:
    def query(args):
        return subprocess.run(
            ["/bin/ps", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
            check=False,
        )

    try:
        result = query(["-axo", "pid=,ppid=,comm="])
    except (OSError, subprocess.SubprocessError):
        return {"available": False, "error_kind": "process"}
    if result.returncode:
        return {"available": False, "error_kind": "process"}
    listing = result.stdout
    initial = process_handoff_metadata(root_pid, listing, {}, bundle)
    commands = {}
    failed = 0
    deadline = time.monotonic() + 20
    relevant = [
        row for row in initial["processes"] if row["kind"] in {"native_cli", "adapter", "python"}
    ]
    for row in relevant[:8]:
        if time.monotonic() >= deadline:
            break
        try:
            result = query(["-ww", "-p", str(row["pid"]), "-o", "args="])
        except (OSError, subprocess.SubprocessError):
            failed += 1
            continue
        if result.returncode:
            failed += 1
        else:
            commands[row["pid"]] = result.stdout.strip()
    return {
        "available": True,
        "failed_argument_queries": failed,
        "argument_query_limit_reached": len(relevant) > 8,
        **process_handoff_metadata(root_pid, listing, commands, bundle),
    }
