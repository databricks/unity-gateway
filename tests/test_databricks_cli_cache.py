"""Unit tests for dbexec Databricks CLI resolution and on-disk CLI cache."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from ucode import config_io, databricks

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="dbexec POSIX shell launcher scripts exist only on POSIX platforms",
)


def _make_executable(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


def _setup_dbexec_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    version: str = "1.31.0",
    resolve_script: str | None = None,
) -> tuple[Path, Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    target_dir = tmp_path / "cache"
    target_dir.mkdir()
    log_file = tmp_path / "calls.log"

    target = _make_executable(
        target_dir / "databricks",
        f"""#!{sys.executable}
import sys
with open({str(log_file)!r}, "a", encoding="utf-8") as f:
    f.write("target:" + " ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:] == ["--version"]:
    print("Databricks CLI v{version}")
elif sys.argv[1:3] == ["auth", "profiles"]:
    print('{{"profiles": [{{"name": "p1", "host": "https://ws.example.com"}}]}}')
else:
    sys.exit(1)
""",
    )

    default_resolve = f"""
import json
print(json.dumps({{"schema_version": 1, "argv_prefix": [{str(target)!r}]}}))
"""
    dbexec = _make_executable(
        tmp_path / "dbexec",
        f"""#!{sys.executable}
import sys
with open({str(log_file)!r}, "a", encoding="utf-8") as f:
    f.write("dbexec:" + " ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:4] == ["repo", "resolve", "databricks"]:
{chr(10).join("    " + ln for ln in (resolve_script or default_resolve).strip().splitlines())}
elif sys.argv[1:4] == ["repo", "run", "databricks"]:
    args = sys.argv[4:]
    if args == ["--version"]:
        print("Databricks CLI v{version}")
    elif args[:2] == ["auth", "profiles"]:
        print('{{"profiles": [{{"name": "wrapper", "host": "https://ws.example.com"}}]}}')
    else:
        sys.exit(1)
else:
    sys.exit(1)
""",
    )

    wrapper = _make_executable(
        bin_dir / "databricks",
        f"#!/bin/bash\nexport DBEXEC_LAUNCH_INSTALLED_TOOL='databricks'\n"
        f"exec '{dbexec}' repo run 'databricks' \"$@\"\n",
    )
    monkeypatch.setenv("PATH", str(bin_dir))
    databricks.clear_databricks_cli_cache()
    return wrapper, target, dbexec, log_file


def test_dbexec_wrapper_resolves_caches_and_bypasses_wrapper_across_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrapper, target, _dbexec, log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)

    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert databricks.databricks_cli_path() == str(wrapper)
    profiles = databricks.list_profile_entries()
    assert [p["name"] for p in profiles] == ["p1"]

    first_calls = log_file.read_text(encoding="utf-8").splitlines()
    assert sorted(first_calls) == sorted(
        [
            "dbexec:repo resolve databricks",
            "target:--version",
            "target:auth profiles --skip-validate --output json",
        ]
    )
    assert not any(call.startswith("dbexec:repo run") for call in first_calls)

    # Simulate a fresh process after dbexec bumps mtime on the CAS hardlink for LRU tracking.
    os.utime(target, (time.time() + 10, time.time() + 10))
    log_file.write_text("", encoding="utf-8")
    databricks.clear_databricks_cli_cache()

    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert databricks.databricks_cli_path() == str(wrapper)
    profiles = databricks.list_profile_entries()
    assert [p["name"] for p in profiles] == ["p1"]
    assert log_file.read_text(encoding="utf-8").splitlines() == [
        "target:auth profiles --skip-validate --output json"
    ]


@pytest.mark.parametrize("reason", ["ttl_expired", "target_replaced", "wrapper_changed"])
def test_dbexec_cache_re_resolves_on_expiry_or_stat_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    wrapper, target, dbexec, log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)
    assert databricks.databricks_cli_version() == (1, 31, 0)

    cache_path = databricks._cli_cache_path()
    if reason == "ttl_expired":
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        for entry in data["dbexec"].values():
            entry["expires_at"] = 0.0
        cache_path.write_text(json.dumps(data), encoding="utf-8")
    elif reason == "target_replaced":
        _make_executable(target, f"#!{sys.executable}\nprint('Databricks CLI v1.32.0')\n")
    else:
        _make_executable(
            wrapper,
            f"#!/bin/bash\n# updated comment\nexport DBEXEC_LAUNCH_INSTALLED_TOOL='databricks'\n"
            f"exec '{dbexec}' repo run 'databricks' \"$@\"\n",
        )

    log_file.write_text("", encoding="utf-8")
    databricks.clear_databricks_cli_cache()

    expected_version = (1, 32, 0) if reason == "target_replaced" else (1, 31, 0)
    assert databricks.databricks_cli_version() == expected_version
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert calls[0] == "dbexec:repo resolve databricks"


def test_in_memory_cache_respects_ttl_for_long_running_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrapper, _target, _dbexec, log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)
    assert databricks.databricks_cli_version() == (1, 31, 0)

    # Advance wall clock past the 1-hour TTL without clearing in-memory cache.
    future = time.time() + 4000
    monkeypatch.setattr(databricks.time, "time", lambda: future)
    log_file.write_text("", encoding="utf-8")

    assert databricks.resolve_databricks_cli(str(wrapper)) != str(wrapper)
    assert log_file.read_text(encoding="utf-8").splitlines() == ["dbexec:repo resolve databricks"]


@pytest.mark.parametrize(
    "resolve_script",
    [
        "import sys\nsys.exit(1)",
        'import json\nprint(json.dumps({"schema_version": 1, "argv_prefix": ["/bin/sh"], "env": {"FOO": "1"}}))',
    ],
    ids=["nonzero-exit", "extra-env"],
)
def test_dbexec_resolve_failure_falls_back_to_wrapper_without_caching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolve_script: str
) -> None:
    wrapper, _target, _dbexec, log_file = _setup_dbexec_fixture(
        tmp_path, monkeypatch, resolve_script=resolve_script
    )

    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert databricks.resolve_databricks_cli(str(wrapper)) == str(wrapper)
    profiles = databricks.list_profile_entries()
    assert [p["name"] for p in profiles] == ["wrapper"]

    assert not databricks._cli_cache_path().exists()
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert "dbexec:repo run databricks auth profiles --skip-validate --output json" in calls


def test_exec_oserror_on_cached_target_invalidates_and_falls_back_to_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrapper, target, _dbexec, _log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)
    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert databricks.resolve_databricks_cli(str(wrapper)) == str(target)

    # Keep the target executable on disk so stat/X_OK checks pass, but give it a broken shebang
    # so execve raises FileNotFoundError inside _run_databricks_cli and triggers wrapper retry.
    _make_executable(target, "#!/nonexistent/interpreter\n")

    profiles = databricks.list_profile_entries()
    assert [p["name"] for p in profiles] == ["wrapper"]
    data = json.loads(databricks._cli_cache_path().read_text(encoding="utf-8"))
    assert data.get("dbexec", {}) == {}


def test_unparseable_target_version_invalidates_and_falls_back_to_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wrapper, target, _dbexec, _log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)
    _make_executable(target, f"#!{sys.executable}\nprint('not a version')\n")

    assert databricks.databricks_cli_version() == (1, 31, 0)
    data = json.loads(databricks._cli_cache_path().read_text(encoding="utf-8"))
    assert data.get("dbexec", {}) == {}


@pytest.mark.parametrize(
    "script",
    [
        "#!/bin/bash\necho Databricks CLI v1.25.0\n",
        "#!/bin/bash\ncd /tmp\nexec '/usr/local/bin/dbexec' repo run 'databricks' \"$@\"\n",
        "#!/bin/bash\nexec '/usr/local/bin/notdbexec' repo run 'databricks' \"$@\"\n",
    ],
    ids=["plain-script", "extra-command", "non-dbexec-basename"],
)
def test_non_dbexec_scripts_are_not_bypassed_or_disk_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    cli = _make_executable(tmp_path / "databricks", script)
    monkeypatch.setenv("PATH", str(tmp_path))
    databricks.clear_databricks_cli_cache()

    assert databricks.resolve_databricks_cli(str(cli)) == str(cli)
    assert not databricks._cli_cache_path().exists()


def test_corrupt_cli_cache_is_tolerated_and_rebuilt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_dbexec_fixture(tmp_path, monkeypatch)
    cache_path = databricks._cli_cache_path()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text("{corrupt json", encoding="utf-8")

    assert databricks.databricks_cli_version() == (1, 31, 0)
    rebuilt = json.loads(cache_path.read_text(encoding="utf-8"))
    assert rebuilt["schema"] == 1
    assert len(rebuilt["dbexec"]) == 1


def test_dry_run_skips_writing_cli_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_dbexec_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(config_io, "_dry_run", True)

    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert not databricks._cli_cache_path().exists()
