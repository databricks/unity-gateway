"""Run the unit tests in a temporary home folder, so they can't touch the developer's own files.

ug works out most of its paths from the home folder when it is imported, so this plugin must load
before any `ucode` module. Programs that a test starts inherit the same folder.

- The folder is emptied after each test. A test once left a Codex backup that a later revert test
  restored over the developer's real profile.
- A test that still reaches the real agent folders, for example through an absolute path, fails
  before it writes. This covers the test process, not the programs it starts.

Live suites sign in with the real home folder, so a run with `UCODE_TEST_WORKSPACE`, or of
`tests/connector_behavior`, keeps it.
"""

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

# Each of these can point ug or an agent back at the developer's own settings.
_LOCATIONS = (
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "COPILOT_HOME",
    "GENIE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
)

# Where ug and the agents keep settings, relative to the home folder.
_AGENT_FOLDERS = (
    ".agents",
    ".claude",
    ".claude.json",
    ".codex",
    ".config/kilo",
    ".config/opencode",
    ".copilot",
    ".cursor",
    ".gemini",
    ".genie",
    ".pi",
    ".ucode",
)
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
_CHECKOUT = Path(__file__).resolve().parent.parent


class RealHomeWrite(BaseException):
    """A test reached the developer's own settings. Not an Exception, so no fallback hides it."""


def _written_paths(event: str, args: tuple) -> tuple:
    if event == "open":
        path, mode, flags = args
        writes = any(c in mode for c in "wax+") if isinstance(mode, str) else flags & _WRITE_FLAGS
        return (path,) if writes else ()
    if event == "os.rename":
        return args[:2]
    return args[:1] if event == "os.remove" else ()


def forbid_writes_to(home: Path) -> None:
    """Fail any write from this process to the agent folders in ``home``. It can't be undone."""
    folders = [os.path.normcase(home / name) for name in _AGENT_FOLDERS]
    checkout = os.path.normcase(_CHECKOUT) + os.sep

    def check(event: str, args: tuple) -> None:
        for path in _written_paths(event, args):
            if not isinstance(path, str | bytes | os.PathLike):
                continue  # An already open file.
            full = os.path.normcase(os.path.abspath(os.fsdecode(path)))
            if full.startswith(checkout):
                continue  # The checkout itself can be in one of these folders.
            if any(full == folder or full.startswith(folder + os.sep) for folder in folders):
                raise RealHomeWrite(f"a test tried to write to the real home folder: {full}")

    sys.addaudithook(check)


def use_temporary_home(environ=os.environ, argv=sys.argv) -> Path | None:
    if environ.get("UCODE_TEST_WORKSPACE", "").strip() or environ.get("UG_TEST_KEEP_HOME"):
        return None
    if any("connector_behavior" in argument for argument in argv):
        environ["UG_TEST_KEEP_HOME"] = "1"  # For pytest-xdist workers, which have other arguments.
        return None
    real = Path.home()
    if os.name != "nt":
        # uv finds its downloads and Python versions from the home folder. Don't fetch them again.
        environ.setdefault("UV_CACHE_DIR", str(real / ".cache" / "uv"))
        environ.setdefault(
            "UV_PYTHON_INSTALL_DIR", str(real / ".local" / "share" / "uv" / "python")
        )
    if (npmrc := real / ".npmrc").is_file():
        # It can name the only registry this machine reaches.
        environ.setdefault("NPM_CONFIG_USERCONFIG", str(npmrc))
    for name in _LOCATIONS:
        environ.pop(name, None)
    home = Path(tempfile.mkdtemp(prefix="ug-test-home-")).resolve()
    atexit.register(shutil.rmtree, home, ignore_errors=True)
    environ["HOME"] = environ["USERPROFILE"] = str(home)
    return home


# A pytest-xdist worker inherits the temporary home, so the first process passes the real one on.
_REAL_HOME = Path(os.environ.setdefault("UG_TEST_REAL_HOME", str(Path.home())))
HOME = use_temporary_home()
if HOME is not None:
    forbid_writes_to(_REAL_HOME)


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_teardown():
    """Empty the temporary home once the test and its fixtures are done."""
    yield
    for child in HOME.iterdir() if HOME is not None else ():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)
