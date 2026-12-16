"""Fixtures for live `ug cloud` tests: an isolated HOME, the installed ug, and Sandbox cleanup."""

from __future__ import annotations

import configparser
import os
import shlex
import shutil
import tempfile
from pathlib import Path

import pytest

from .support import (
    SandboxLedger,
    cloud_environment,
    fresh_token,
    run_command,
)

PROFILE_ENV = "UG_CLOUD_IT_PROFILE"
UG_ENV = "UG_CLOUD_IT_UG"
CONFIG_ENV = "UG_CLOUD_IT_DATABRICKS_CONFIG"


def pytest_configure(config):
    boundary = config.getoption("confcutdir")
    if boundary is None or Path(boundary).resolve() != Path(__file__).parent:
        raise pytest.UsageError(
            "Run with -c tests/cloud_integration/pytest.ini --confcutdir=tests/cloud_integration "
            "so the unit-test fixtures are excluded."
        )


def pytest_collection_modifyitems(config, items):
    if os.environ.get(PROFILE_ENV, "").strip():
        return
    skip = pytest.mark.skip(
        reason=f"set {PROFILE_ENV} to a Databricks CLI profile to run the billable Sandbox tests"
    )
    for item in items:
        item.add_marker(skip)


@pytest.fixture(scope="session")
def profile() -> str:
    return os.environ[PROFILE_ENV].strip()


@pytest.fixture(scope="session")
def ug_binary() -> str:
    found = os.environ.get(UG_ENV) or shutil.which("ug")
    if not found or not Path(found).is_file():
        pytest.fail(f"Install ug, or point {UG_ENV} at the binary under test.")
    return found


@pytest.fixture(scope="session")
def workdir():
    with tempfile.TemporaryDirectory(prefix="ug-cloud-it-") as path:
        yield Path(path)


@pytest.fixture(scope="session")
def cloud_env(profile, workdir) -> dict[str, str]:
    home = workdir / "home"
    home.mkdir()
    source = Path(os.environ.get(CONFIG_ENV) or Path("~/.databrickscfg").expanduser())
    return cloud_environment(home, profile, source)


@pytest.fixture(scope="session")
def ledger(profile, cloud_env, workdir):
    """Snapshots Sandboxes first and, however the session ends, deletes only what this run owns."""
    ledger = SandboxLedger(profile, cloud_env, workdir / "stderr")
    ledger.snapshot()
    try:
        yield ledger
    finally:
        problems = ledger.cleanup()
        if problems:
            pytest.fail("Sandbox cleanup: " + "; ".join(problems), pytrace=False)


@pytest.fixture(scope="session")
def ug(ug_binary, profile, cloud_env, workdir, ledger):
    """Run `ug cloud --profile P ...` as a user would; extra environment is per call."""

    def invoke(
        *args: str, timeout: float = 900, stdin: str = "", env: dict[str, str] | None = None
    ):
        argv = [ug_binary, *args]
        return run_command(
            argv, {**cloud_env, **(env or {})}, workdir / "stderr", timeout=timeout, stdin=stdin
        )

    return invoke


@pytest.fixture(scope="session")
def cloud(ug, profile):
    """`ug cloud` against the opted-in profile; pass the rest of the command line."""

    def invoke(*args: str, **kwargs):
        return ug("cloud", "--profile", profile, *args, **kwargs)

    return invoke


@pytest.fixture(scope="session")
def local_ug_version(ug) -> str:
    result = ug("--version", timeout=60)
    assert result.returncode == 0, result.tail()
    return result.stdout.strip()


@pytest.fixture(scope="session")
def workspace_host(cloud_env) -> str:
    parser = configparser.RawConfigParser()
    parser.read(cloud_env["DATABRICKS_CONFIG_FILE"])
    return parser.get(os.environ[PROFILE_ENV].strip(), "host").rstrip("/")


@pytest.fixture(scope="session")
def shared_sandbox(ledger) -> str:
    """One kept Sandbox that the launch-option tests reuse through `--id`, to bound the cost."""
    return ledger.create(f"ug-cloud-it-shared-{fresh_token()}")


@pytest.fixture(scope="session")
def sandbox_exec(ledger, workdir):
    """Run a shell command inside a Sandbox with the CLI's own SSH, independent of ug cloud."""

    def execute(sandbox_id: str, command: str, timeout: float = 180):
        return ledger.databricks(
            "sandbox", "ssh", sandbox_id, "--", f"bash -lc {shlex.quote(command)}", timeout=timeout
        )

    return execute
