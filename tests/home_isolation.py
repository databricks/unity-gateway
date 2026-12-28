"""Run the unit tests in a temporary home folder, so they can't touch the developer's own files.

ug works out most of its paths from the home folder when it is imported, so this plugin must load
before any `ucode` module. Programs that a test starts inherit the same folder.

Live suites sign in with the real home folder, so a run with `UCODE_TEST_WORKSPACE` keeps it.
"""

import atexit
import os
import shutil
import tempfile
from pathlib import Path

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


def use_temporary_home(environ=os.environ) -> Path | None:
    if environ.get("UCODE_TEST_WORKSPACE", "").strip():
        return None
    real = Path.home()
    if os.name != "nt":
        # uv finds its downloads and Python versions from the home folder. Don't fetch them again.
        environ.setdefault("UV_CACHE_DIR", str(real / ".cache" / "uv"))
        environ.setdefault(
            "UV_PYTHON_INSTALL_DIR", str(real / ".local" / "share" / "uv" / "python")
        )
    for name in _LOCATIONS:
        environ.pop(name, None)
    home = Path(tempfile.mkdtemp(prefix="ug-test-home-")).resolve()
    atexit.register(shutil.rmtree, home, ignore_errors=True)
    environ["HOME"] = environ["USERPROFILE"] = str(home)
    return home


HOME = use_temporary_home()
