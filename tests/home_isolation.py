"""Run the unit tests in a temporary home folder, so they can't touch the developer's own files.

ug works out most of its paths from the home folder when it is imported, so this plugin must load
before any `ucode` module. Programs that a test starts inherit the same folder.

- The folder is emptied after each test. A test once left a Codex backup that a later revert test
  restored over the developer's real profile.
- A test that still reaches the real agent folders, for example through an absolute path, fails
  before it writes. This covers the test process, not the programs it starts, and it goes by the path
  the test used: it doesn't follow links or see a path relative to an open folder.
- A test that runs `sudo` or writes to machine-wide settings (`/etc`, or ug's folders in
  `/Library/Application Support`, Program Files and ProgramData) fails too.
  Programs that a test starts find a `sudo` on PATH that always fails. That doesn't stop one that runs
  `/usr/bin/sudo`, as ug does.

Live suites sign in with the real home folder, so a run with `UCODE_TEST_WORKSPACE`, or of
`tests/connector_behavior`, keeps it. So does any run that inherits `UG_TEST_KEEP_HOME`, which is how
the connector suite tells its pytest-xdist workers.
"""

import atexit
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

import pytest

# Each of these can point ug or an agent back at the developer's own settings.
_LOCATIONS = (
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "COPILOT_HOME",
    "DATABRICKS_CONFIG_FILE",
    "GENIE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
)

# Where ug, the agents and the Databricks CLI keep settings, relative to the home folder.
_AGENT_FOLDERS = (
    ".agents",
    ".claude",
    ".claude.json",
    ".codex",
    ".config/kilo",
    ".config/opencode",
    ".copilot",
    ".cursor",
    ".databricks",
    ".databrickscfg",
    ".gemini",
    ".genie",
    ".pi",
    ".ucode",
    *(
        f"{folder}/{name}"
        for folder in (".config", "Library/Application Support", "AppData/Local", "AppData/Roaming")
        for name in ("Claude-3p", "Code/User", "Code - Insiders/User")
    ),
)
# Where ug keeps machine-wide settings on macOS, besides /etc.
_MACOS_MACHINE_FOLDERS = tuple(
    f"/Library/Application Support/{name}"
    for name in ("Claude", "ClaudeCode", "GitHubCopilot", "kilo", "opencode", "UnityGateway")
)
# The same on Windows: the environment variable and the folders in it.
_WINDOWS_MACHINE_FOLDERS = {
    "ProgramFiles": ("Claude", "ClaudeCode", "GitHubCopilot", "UnityGateway"),
    "ProgramData": ("kilo", "OpenAI", "opencode", "UnityGateway"),
}
# pytest options whose value can name the live suite without running it.
_FILTERS = ("-k", "-m", "--deselect", "--ignore", "--ignore-glob")
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
_CHECKOUT = Path(__file__).resolve().parent.parent
_LIVE_SUITE = _CHECKOUT / "tests" / "connector_behavior"


class RealHomeWrite(BaseException):
    """A test reached the developer's own settings. Not an Exception, so no fallback hides it."""


class MachineWideWrite(BaseException):
    """A test ran `sudo` or tried to write to ug's machine-wide settings."""


def _written_paths(event: str, args: tuple) -> list[str]:
    """The full paths an audit event changes."""
    if event == "open":
        path, mode, flags = args
        writes = any(c in mode for c in "wax+") if isinstance(mode, str) else flags & _WRITE_FLAGS
        changes = [(path, -1)] if writes else []
    elif event == "os.rename":
        changes = [(args[0], args[2]), (args[1], args[3])]
    elif event in ("os.remove", "os.rmdir", "shutil.rmtree"):
        changes = [args]
    elif event == "os.mkdir":
        changes = [] if os.path.isdir(args[0]) else [(args[0], args[2])]
    elif event == "os.chmod":
        changes = [(args[0], args[2])]
    elif event == "os.truncate":
        changes = [(args[0], -1)]
    elif event in ("os.symlink", "os.link"):
        changes = [(args[1], args[-1])]
    else:
        return []
    return [
        os.path.abspath(os.fsdecode(path))
        for path, folder in changes
        # Skip an already open file, and a name inside an open folder: `shutil.rmtree` deletes that
        # way, after its own event has named the whole folder.
        if isinstance(path, str | bytes | os.PathLike)
        and (folder in (None, -1) or os.path.isabs(os.fsdecode(path)))
    ]


def forbid_writes_to(home: Path) -> None:
    """Fail any write from this process to the agent folders in ``home``. It can't be undone."""
    folders = [os.path.normcase(home / name) for name in _AGENT_FOLDERS]
    checkout = os.path.normcase(_CHECKOUT) + os.sep

    def check(event: str, args: tuple) -> None:
        for path in _written_paths(event, args):
            full = os.path.normcase(path)
            if full.startswith(checkout):
                continue  # The checkout itself can be in one of these folders.
            # Moving or deleting a parent folder takes the agent's folder with it.
            if any(
                full == folder
                or full.startswith(folder + os.sep)
                or (event != "open" and folder.startswith(full.rstrip(os.sep) + os.sep))
                for folder in folders
            ):
                raise RealHomeWrite(f"a test tried to write to the real home folder: {full}")

    sys.addaudithook(check)


def forbid_machine_wide_changes(environ=os.environ) -> None:
    """Fail any `sudo` or write to machine-wide settings. `sudo` can work without a password."""
    # Read now: a test can point these variables at its own folder.
    folders = ["/etc", *(_MACOS_MACHINE_FOLDERS if sys.platform == "darwin" else ())]
    if os.name == "nt":
        folders = [
            os.path.join(environ[root], name)
            for root, names in _WINDOWS_MACHINE_FOLDERS.items()
            for name in names
            if environ.get(root)
        ]
    prefixes = tuple(os.path.normcase(folder) + os.sep for folder in folders)

    def check(event: str, args: tuple) -> None:
        if event == "subprocess.Popen":
            executable, command = args[:2]
            first = command if isinstance(command, str | bytes | os.PathLike) else command[0]
            for program in (executable, first):
                if program and os.path.basename(os.fsdecode(program)) == "sudo":
                    raise MachineWideWrite(f"a test tried to run sudo: {command}")
        for path in _written_paths(event, args):
            if (os.path.normcase(path) + os.sep).startswith(prefixes):
                raise MachineWideWrite(f"a test tried to write to {path}")

    sys.addaudithook(check)
    if os.name == "nt":
        return
    stubs = Path(tempfile.mkdtemp(prefix="ug-test-bin-"))
    atexit.register(shutil.rmtree, stubs, ignore_errors=True)
    (stubs / "sudo").write_text("#!/bin/sh\necho 'sudo is off in ug tests' >&2\nexit 1\n")
    (stubs / "sudo").chmod(0o755)
    environ["PATH"] = f"{stubs}{os.pathsep}{environ.get('PATH', '')}"


def _runs_live_suite(argv: list[str]) -> bool:
    """Whether a path argument names the live suite, or a test in it."""
    return any(
        not argument.startswith("-")
        and previous not in _FILTERS
        and Path(argument.split("::")[0]).resolve().is_relative_to(_LIVE_SUITE)
        for previous, argument in zip(["", *argv], argv, strict=False)
    )


def use_temporary_home(environ=os.environ, argv=sys.argv) -> Path | None:
    if environ.get("UCODE_TEST_WORKSPACE", "").strip() or environ.get("UG_TEST_KEEP_HOME"):
        return None
    if _runs_live_suite(argv):
        environ["UG_TEST_KEEP_HOME"] = "1"  # For pytest-xdist workers, which have other arguments.
        return None
    real = Path.home()
    local = Path(environ.get("LOCALAPPDATA") or real / "AppData" / "Local")
    roaming = Path(environ.get("APPDATA") or real / "AppData" / "Roaming")
    windows = os.name == "nt"
    cache = Path(environ.get("XDG_CACHE_HOME") or real / ".cache")
    data = Path(environ.get("XDG_DATA_HOME") or real / ".local" / "share")
    # uv and npm find their downloads, and uv its Python versions, from these folders. Don't fetch
    # them again.
    uv_cache = local / "uv" / "cache" if windows else cache / "uv"
    environ.setdefault("UV_CACHE_DIR", str(uv_cache))
    environ.setdefault("UV_PYTHON_INSTALL_DIR", str((roaming if windows else data) / "uv/python"))
    environ.setdefault("NPM_CONFIG_CACHE", str(local / "npm-cache" if windows else real / ".npm"))
    if (npmrc := real / ".npmrc").is_file():
        # It can name the only registry this machine reaches.
        environ.setdefault("NPM_CONFIG_USERCONFIG", str(npmrc))
    for name in _LOCATIONS:
        environ.pop(name, None)
    home = Path(tempfile.mkdtemp(prefix="ug-test-home-")).resolve()
    atexit.register(shutil.rmtree, home, ignore_errors=True)
    environ["HOME"] = environ["USERPROFILE"] = str(home)
    if windows:
        environ["LOCALAPPDATA"] = str(home / "AppData" / "Local")
        environ["APPDATA"] = str(home / "AppData" / "Roaming")
    return home


# A pytest-xdist worker inherits the temporary home, so the first process passes the real one on.
_REAL_HOME = Path(os.environ.setdefault("UG_TEST_REAL_HOME", str(Path.home())))
HOME = use_temporary_home()
if HOME is not None:
    forbid_writes_to(_REAL_HOME)
    forbid_machine_wide_changes()


def _empty(home: Path) -> None:
    home.mkdir(exist_ok=True)  # The test can have deleted it.
    home.chmod(0o700)
    for folder, folders, files in os.walk(home):
        # A test can leave folders it made read-only. Windows won't delete a read-only file either.
        for name in folders + (files if os.name == "nt" else []):
            path = Path(folder, name)
            if not (path.is_symlink() or path.is_junction()):
                path.chmod(0o700)
    for child in home.iterdir():
        if child.is_dir() and not (child.is_symlink() or child.is_junction()):
            shutil.rmtree(child)
        else:
            child.unlink()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown():
    """Empty the temporary home once the test and its fixtures are done."""
    try:
        return (yield)
    finally:
        # A program the test started can still be writing there, or hold a file open on Windows.
        for attempt in range(10) if HOME else ():
            try:
                _empty(HOME)
                break
            except OSError:
                if attempt == 9:
                    raise  # The next test would see what is left.
                time.sleep(0.2)
