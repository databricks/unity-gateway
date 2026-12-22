"""Unit tests for dbexec Databricks CLI resolution and on-disk CLI cache."""

from __future__ import annotations

import json
import sys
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
from pathlib import Path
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
from pathlib import Path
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
    wrapper, _target, _dbexec, log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)

    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert databricks.databricks_cli_path() == str(wrapper)
    profiles = databricks.list_profile_entries()
    assert [p["name"] for p in profiles] == ["p1"]

    first_calls = log_file.read_text(encoding="utf-8").splitlines()
    assert first_calls == [
        "dbexec:repo resolve databricks",
        "target:--version",
        "target:auth profiles --skip-validate --output json",
    ]

    # Simulate a fresh process: clear in-memory caches, keep the disk cache under APP_DIR.
    log_file.write_text("", encoding="utf-8")
    databricks.clear_databricks_cli_cache()

    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert databricks.databricks_cli_path() == str(wrapper)
    profiles = databricks.list_profile_entries()
    assert [p["name"] for p in profiles] == ["p1"]

    second_calls = log_file.read_text(encoding="utf-8").splitlines()
    assert second_calls == ["target:auth profiles --skip-validate --output json"]


@pytest.mark.parametrize("reason", ["ttl_expired", "target_replaced"])
def test_dbexec_cache_re_resolves_on_expiry_or_target_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    _wrapper, target, _dbexec, log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)
    assert databricks.databricks_cli_version() == (1, 31, 0)

    cache_path = config_io.APP_DIR / "databricks-cli-cache.json"
    if reason == "ttl_expired":
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        for entry in data["dbexec"].values():
            entry["expires_at"] = 0.0
        cache_path.write_text(json.dumps(data), encoding="utf-8")
    else:
        _make_executable(
            target,
            f"#!{sys.executable}\nprint('Databricks CLI v1.32.0')\n",
        )

    log_file.write_text("", encoding="utf-8")
    databricks.clear_databricks_cli_cache()

    expected_version = (1, 31, 0) if reason == "ttl_expired" else (1, 32, 0)
    assert databricks.databricks_cli_version() == expected_version
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert calls[0] == "dbexec:repo resolve databricks"


@pytest.mark.parametrize(
    "resolve_script",
    [
        "import sys\nsys.exit(1)",
        'import json\nprint(json.dumps({"schema_version": 1, "argv_prefix": ["/bin/a", "/bin/b"]}))',
        'import json\nprint(json.dumps({"schema_version": 1, "argv_prefix": ["/bin/sh"], "env": {"FOO": "1"}}))',
    ],
    ids=["nonzero-exit", "multi-argv", "extra-env"],
)
def test_dbexec_resolve_failure_falls_back_to_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolve_script: str
) -> None:
    wrapper, _target, _dbexec, log_file = _setup_dbexec_fixture(
        tmp_path, monkeypatch, resolve_script=resolve_script
    )

    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert databricks.resolve_databricks_cli(str(wrapper)) == str(wrapper)
    profiles = databricks.list_profile_entries()
    assert [p["name"] for p in profiles] == ["wrapper"]

    cache_path = config_io.APP_DIR / "databricks-cli-cache.json"
    if cache_path.exists():
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        assert data.get("dbexec", {}) == {}
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert "dbexec:repo run databricks auth profiles --skip-validate --output json" in calls


def test_cached_target_missing_at_exec_invalidates_and_falls_back_to_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrapper, target, _dbexec, log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)
    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert databricks.resolve_databricks_cli(str(wrapper)) == str(target)

    # Remove the resolved binary and make re-resolution fail so execution must use the wrapper.
    target.unlink()
    _make_executable(
        tmp_path / "dbexec",
        f"""#!{sys.executable}
import sys
if sys.argv[1:4] == ["repo", "run", "databricks"]:
    print('{{"profiles": [{{"name": "wrapper-fallback", "host": "https://ws.example.com"}}]}}')
else:
    sys.exit(1)
""",
    )

    profiles = databricks.list_profile_entries()
    assert [p["name"] for p in profiles] == ["wrapper-fallback"]
    cache_path = config_io.APP_DIR / "databricks-cli-cache.json"
    data = json.loads(cache_path.read_text(encoding="utf-8"))
    assert data.get("dbexec", {}) == {}


def test_regular_binary_caches_version_until_stat_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_file = tmp_path / "calls.log"
    cli = _make_executable(
        tmp_path / "databricks",
        f"""#!{sys.executable}
with open({str(log_file)!r}, "a", encoding="utf-8") as f:
    f.write("v1\\n")
print("Databricks CLI v1.25.0")
""",
    )
    monkeypatch.setenv("PATH", str(tmp_path))
    databricks.clear_databricks_cli_cache()

    assert databricks.databricks_cli_version() == (1, 25, 0)
    assert log_file.read_text(encoding="utf-8").splitlines() == ["v1"]

    databricks.clear_databricks_cli_cache()
    assert databricks.databricks_cli_version() == (1, 25, 0)
    assert log_file.read_text(encoding="utf-8").splitlines() == ["v1"]

    # Replace the binary with a different size/content so stat changes and busts the cache.
    _make_executable(
        cli,
        f"""#!{sys.executable}
with open({str(log_file)!r}, "a", encoding="utf-8") as f:
    f.write("v2\\n")
print("Databricks CLI v1.26.0 # upgraded binary")
""",
    )
    databricks.clear_databricks_cli_cache()
    assert databricks.databricks_cli_version() == (1, 26, 0)
    assert log_file.read_text(encoding="utf-8").splitlines() == ["v1", "v2"]


def test_dry_run_skips_writing_cli_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_dbexec_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(config_io, "_dry_run", True)

    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert not (config_io.APP_DIR / "databricks-cli-cache.json").exists()
