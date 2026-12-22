"""Unit tests for dbexec Databricks CLI resolution and on-disk CLI cache."""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from ucode import config_io, databricks

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="dbexec POSIX shell launcher scripts exist only on POSIX platforms",
)


@pytest.fixture(autouse=True)
def _isolate_cli_cache() -> Iterator[None]:
    databricks.clear_databricks_cli_cache()
    yield
    databricks.clear_databricks_cli_cache()


def _reset_in_memory_cache() -> None:
    """Simulate a fresh process while keeping the on-disk cache intact."""
    databricks._DISCOVERED_DATABRICKS_CLIS_ORDERED = None
    with databricks._CLI_CACHE_LOCK:
        databricks._DBEXEC_TARGET_CACHE.clear()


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
    _reset_in_memory_cache()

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
    now = [1_700_000_000.0]
    monkeypatch.setattr(databricks, "_cli_cache_now", lambda: now[0])
    wrapper, target, dbexec, log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)
    assert databricks.databricks_cli_version() == (1, 31, 0)

    if reason == "ttl_expired":
        now[0] += 4000.0
    elif reason == "target_replaced":
        _make_executable(target, f"#!{sys.executable}\nprint('Databricks CLI v1.32.0')\n")
    else:
        _make_executable(
            wrapper,
            f"#!/bin/bash\n# updated comment\nexport DBEXEC_LAUNCH_INSTALLED_TOOL='databricks'\n"
            f"exec '{dbexec}' repo run 'databricks' \"$@\"\n",
        )

    log_file.write_text("", encoding="utf-8")
    _reset_in_memory_cache()

    expected_version = (1, 32, 0) if reason == "target_replaced" else (1, 31, 0)
    assert databricks.databricks_cli_version() == expected_version
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert "dbexec:repo resolve databricks" in calls


def test_clear_databricks_cli_cache_drops_disk_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wrapper, _target, _dbexec, log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)
    assert databricks.databricks_cli_version() == (1, 31, 0)

    log_file.write_text("", encoding="utf-8")
    databricks.clear_databricks_cli_cache()

    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert "dbexec:repo resolve databricks" in log_file.read_text(encoding="utf-8").splitlines()


def test_in_memory_cache_revalidates_on_ttl_expiry_and_wrapper_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_700_000_000.0]
    monkeypatch.setattr(databricks, "_cli_cache_now", lambda: now[0])
    wrapper, target, _dbexec, log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)
    assert databricks.resolve_databricks_cli(str(wrapper)) == str(target)

    # Advance local clock past 1h TTL without clearing in-memory cache.
    now[0] += 4000.0
    log_file.write_text("", encoding="utf-8")
    assert databricks.resolve_databricks_cli(str(wrapper)) == str(target)
    assert log_file.read_text(encoding="utf-8").splitlines() == ["dbexec:repo resolve databricks"]

    # Replace wrapper before TTL expiry: warm memory hit must detect wrapper change immediately.
    _make_executable(wrapper, "#!/bin/bash\necho Databricks CLI v1.99.0\n")
    assert databricks.resolve_databricks_cli(str(wrapper)) == str(wrapper)


@pytest.mark.parametrize(
    "resolve_script",
    [
        "import sys\nsys.exit(1)",
        'import json\nprint(json.dumps({"schema_version": 1, "argv_prefix": ["/bin/sh"], "env": {"FOO": "1"}}))',
    ],
    ids=["nonzero-exit", "extra-env"],
)
def test_dbexec_resolve_failure_falls_back_to_wrapper_and_persists_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolve_script: str
) -> None:
    now = [1_700_000_000.0]
    monkeypatch.setattr(databricks, "_cli_cache_now", lambda: now[0])
    wrapper, _target, _dbexec, log_file = _setup_dbexec_fixture(
        tmp_path, monkeypatch, resolve_script=resolve_script
    )

    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert databricks.resolve_databricks_cli(str(wrapper)) == str(wrapper)
    profiles = databricks.list_profile_entries()
    assert [p["name"] for p in profiles] == ["wrapper"]

    # Backoff persists across a fresh process so short-lived helpers skip re-probing for 60s.
    log_file.write_text("", encoding="utf-8")
    _reset_in_memory_cache()
    assert databricks.resolve_databricks_cli(str(wrapper)) == str(wrapper)
    assert log_file.read_text(encoding="utf-8").splitlines() == []

    # After 60s backoff expires, resolution retries.
    now[0] += 61.0
    assert databricks.resolve_databricks_cli(str(wrapper)) == str(wrapper)
    assert log_file.read_text(encoding="utf-8").splitlines() == ["dbexec:repo resolve databricks"]


def test_exec_oserror_on_cached_target_falls_back_to_wrapper_with_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_700_000_000.0]
    monkeypatch.setattr(databricks, "_cli_cache_now", lambda: now[0])
    wrapper, target, _dbexec, log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)
    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert databricks.resolve_databricks_cli(str(wrapper)) == str(target)

    # Overwrite in place to the exact same byte size so (dev, ino, size) stays identical,
    # ensuring the warm cache hit passes stat validation and execve raises FileNotFoundError
    # inside _run_databricks_cli's OSError fallback.
    original_size = target.stat().st_size
    broken = "#!/nonexistent/interpreter\n"
    padded = broken + ("#" * (original_size - len(broken)))
    assert len(padded.encode("utf-8")) == original_size
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(padded)

    log_file.write_text("", encoding="utf-8")
    profiles = databricks.list_profile_entries()
    assert [p["name"] for p in profiles] == ["wrapper"]
    assert log_file.read_text(encoding="utf-8").splitlines() == [
        "dbexec:repo run databricks auth profiles --skip-validate --output json"
    ]

    # Backoff keeps subsequent calls on the wrapper until 60s passes.
    log_file.write_text("", encoding="utf-8")
    _reset_in_memory_cache()
    assert databricks.resolve_databricks_cli(str(wrapper)) == str(wrapper)
    assert log_file.read_text(encoding="utf-8").splitlines() == []

    now[0] += 61.0
    databricks.resolve_databricks_cli(str(wrapper))
    assert log_file.read_text(encoding="utf-8").splitlines() == ["dbexec:repo resolve databricks"]


def test_unparseable_target_version_falls_back_to_wrapper_for_subsequent_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_700_000_000.0]
    monkeypatch.setattr(databricks, "_cli_cache_now", lambda: now[0])
    _wrapper, target, _dbexec, log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)
    _make_executable(target, f"#!{sys.executable}\nprint('not a version')\n")

    assert databricks.databricks_cli_version() == (1, 31, 0)

    # Subsequent profile lookup must stay on the wrapper during backoff, not re-run the bad target.
    log_file.write_text("", encoding="utf-8")
    profiles = databricks.list_profile_entries()
    assert [p["name"] for p in profiles] == ["wrapper"]
    assert log_file.read_text(encoding="utf-8").splitlines() == [
        "dbexec:repo run databricks auth profiles --skip-validate --output json"
    ]


@pytest.mark.parametrize(
    "template",
    [
        "#!/bin/bash\necho Databricks CLI v1.25.0\n",
        "#!/bin/bash\ncd /tmp\nexec '{dbexec}' repo run 'databricks' \"$@\"\n",
        "#!/bin/bash\nexport DBEXEC_VERSION='1.0.0'\nexec '{dbexec}' repo run 'databricks' \"$@\"\n",
        "#!/bin/bash\nexport DBEXEC_LAUNCH_INSTALLED_TOOL='databricks'; exit 1\nexec '{dbexec}' repo run 'databricks' \"$@\"\n",
        "#!/bin/bash\nexec '{notdbexec}' repo run 'databricks' \"$@\"\n",
        "#!/bin/bash\nexec dbexec repo run 'databricks' \"$@\"\n",
    ],
    ids=[
        "plain-script",
        "extra-command",
        "other-dbexec-export",
        "shell-operator-in-export",
        "non-dbexec-basename",
        "relative-dbexec",
    ],
)
def test_non_dbexec_scripts_are_not_bypassed_or_disk_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, template: str
) -> None:
    # Point at real executables that return a valid resolve payload and log any call,
    # so only the launcher template/basename/absolute-path guards can reject them.
    log_file = tmp_path / "resolve.log"
    resolver = (
        f"#!{sys.executable}\n"
        f"open({str(log_file)!r}, 'a', encoding='utf-8').write('called\\n')\n"
        f'print(\'{{"schema_version": 1, "argv_prefix": ["/bin/sh"]}}\')\n'
    )
    dbexec = _make_executable(tmp_path / "dbexec", resolver)
    notdbexec = _make_executable(tmp_path / "notdbexec", resolver)
    cli = _make_executable(
        tmp_path / "databricks", template.format(dbexec=dbexec, notdbexec=notdbexec)
    )
    monkeypatch.setenv("PATH", str(tmp_path))

    assert databricks.resolve_databricks_cli(str(cli)) == str(cli)
    assert not log_file.exists()
    assert not databricks._cli_cache_path().exists()


def test_root_process_skips_dbexec_bypass_and_disk_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrapper, _target, _dbexec, log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(databricks.os, "geteuid", lambda: 0)

    assert databricks.resolve_databricks_cli(str(wrapper)) == str(wrapper)
    assert not log_file.exists()
    assert not databricks._cli_cache_path().exists()


def test_group_writable_cache_file_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wrapper, _target, _dbexec, log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)
    assert databricks.databricks_cli_version() == (1, 31, 0)

    cache_path = databricks._cli_cache_path()
    cache_path.chmod(0o664)
    log_file.write_text("", encoding="utf-8")
    _reset_in_memory_cache()

    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert "dbexec:repo resolve databricks" in log_file.read_text(encoding="utf-8").splitlines()


def test_corrupt_cli_cache_is_tolerated_and_rebuilt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wrapper, _target, _dbexec, log_file = _setup_dbexec_fixture(tmp_path, monkeypatch)
    cache_path = databricks._cli_cache_path()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text("{corrupt json", encoding="utf-8")

    assert databricks.databricks_cli_version() == (1, 31, 0)

    # Confirm the rebuilt cache works on a fresh process with zero dbexec calls.
    log_file.write_text("", encoding="utf-8")
    _reset_in_memory_cache()
    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert log_file.read_text(encoding="utf-8").splitlines() == []


def test_dry_run_skips_writing_cli_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_dbexec_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(config_io, "_dry_run", True)

    assert databricks.databricks_cli_version() == (1, 31, 0)
    assert not databricks._cli_cache_path().exists()
