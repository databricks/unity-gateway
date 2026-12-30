"""Subprocess helpers for cross-platform command resolution, quoting, and text encoding."""

from __future__ import annotations

import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
from pathlib import Path, PureWindowsPath
from typing import Any

# Launch lines of npm's cmd-shim (the last line containing `%*`). A JS entry point
# run by node:   ... & "%_prog%"  "%dp0%\node_modules\@openai\codex\bin\codex.js" %*
# or a bundled native binary:   "%dp0%\node_modules\opencode-ai\bin\opencode.exe"   %*
# Older shims spell the directory `%~dp0` and name `node` / `"%~dp0\node.exe"` directly.
_SHIM_DIR = r'"%~?dp0%?\\'
_NPM_SHIM_EXE = re.compile(_SHIM_DIR + r'(?P<target>[^"]+\.exe)"\s+%\*', re.IGNORECASE)
_NPM_SHIM_NODE_SCRIPT = re.compile(
    r'(?:^|[&\s])(?:"%_prog%"|node|'
    + _SHIM_DIR
    + r'node\.exe")\s+'
    + _SHIM_DIR
    + r'(?P<target>[^"]+\.[cm]?js)"\s+%\*$',
    re.IGNORECASE,
)


def _unwrap_npm_shim(shim: str) -> list[str] | None:
    """Return direct argv to bypass cmd.exe argument re-parsing for npm shims."""
    try:
        lines = Path(shim).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    launch = next((line.strip() for line in reversed(lines) if "%*" in line), "")
    shim_dir = Path(shim).parent

    def in_shim_dir(relative: str) -> Path:
        return shim_dir.joinpath(*relative.split("\\"))

    if match := _NPM_SHIM_EXE.fullmatch(launch):
        target = in_shim_dir(match["target"])
        return [str(target)] if target.is_file() else None
    if match := _NPM_SHIM_NODE_SCRIPT.search(launch):
        script = in_shim_dir(match["target"])
        bundled_node = shim_dir / "node.exe"
        node = str(bundled_node) if bundled_node.is_file() else shutil.which("node")
        return [node, str(script)] if node and script.is_file() else None
    return None


def resolve_command(argv: list[str]) -> list[str]:
    if os.name != "nt" or not argv:
        # POSIX resolves commands itself; retain the original argv unchanged.
        return argv
    resolved = shutil.which(argv[0])
    if not resolved:
        return argv
    if resolved.lower().endswith(".cmd") and (program := _unwrap_npm_shim(resolved)):
        return [*program, *argv[1:]]
    return [resolved, *argv[1:]]


def shell_command(argv: list[str]) -> str:
    """Quote ``argv`` as one command string for the platform's shell."""
    if platform.system() == "Windows":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def bash_command(argv: list[str]) -> str:
    """Quote Bash commands even when Windows is the host, as in native Claude hooks."""
    executable = PureWindowsPath(argv[0])
    if executable.is_absolute():
        argv = [executable.as_posix(), *argv[1:]]
    return shlex.join(argv)


def _resolved_args(
    args: list[str] | str, *, shell: bool = False, executable: str | None = None
) -> list[str] | str:
    """Leave caller-controlled shell and executable interpretation unchanged."""
    if isinstance(args, list) and not shell and executable is None:
        return resolve_command(args)
    return args


def _with_text_defaults(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Avoid locale-dependent CLI text decoding unless the caller opts in."""
    if not any(kwargs.get(name) for name in ("text", "universal_newlines", "encoding", "errors")):
        return kwargs
    kwargs = kwargs.copy()
    kwargs.setdefault("encoding", "utf-8")
    kwargs.setdefault("errors", "replace")
    return kwargs


def run(args: list[str] | str, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    """Like subprocess.run, with Windows command resolution and UTF-8 text defaults."""
    kwargs = _with_text_defaults(kwargs)
    return subprocess.run(
        _resolved_args(
            args,
            shell=kwargs.get("shell", False),
            executable=kwargs.get("executable"),
        ),
        **kwargs,
    )


_TERMINAL_ESCAPE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]"
)
_MAX_FAILURE_DETAIL_CHARS = 500


def failure_detail(exc: subprocess.CalledProcessError) -> str:
    """One sentence explaining a failed command: its stderr, else its stdout, else its exit code."""
    for output in (exc.stderr, exc.stdout):
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        if not isinstance(output, str):
            continue
        detail = " ".join(_TERMINAL_ESCAPE.sub("", output).split())
        if not detail:
            continue
        if len(detail) > _MAX_FAILURE_DETAIL_CHARS:
            detail = detail[: _MAX_FAILURE_DETAIL_CHARS - 1].rstrip() + "…"
        return detail if detail.endswith((".", "!", "?", "…")) else f"{detail}."
    return f"it printed nothing and exited with code {exc.returncode}."


# What `popen` returns, for code outside this module to name.
type Process = subprocess.Popen[Any]


def popen(args: list[str] | str, **kwargs: Any) -> Process:
    """Like subprocess.Popen, with Windows command resolution and UTF-8 text defaults."""
    kwargs = _with_text_defaults(kwargs)
    return subprocess.Popen(
        _resolved_args(
            args,
            shell=kwargs.get("shell", False),
            executable=kwargs.get("executable"),
        ),
        **kwargs,
    )


def kill_pid(pid: int) -> None:
    """Kill process ``pid`` at once, as ``Popen.kill`` does: SIGKILL on POSIX, which Windows
    lacks, and TerminateProcess there."""
    os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
