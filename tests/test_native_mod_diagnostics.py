"""Exercise native-command timeout diagnostics with real subprocesses."""

import json
import os
import subprocess
import sys

import pytest

from tests.native_claude.command_diagnostics import run_native_mod_command


# The timeout path always burns its full deadline, so run it only in the native-mod
# CI job, which sets UCODE_NATIVE_MOD_DIAGNOSTICS and lists this file in its pytest
# call — not in every unit shard or default local run.
@pytest.mark.skipif(
    not os.environ.get("UCODE_NATIVE_MOD_DIAGNOSTICS"),
    reason="timeout-path test runs only in the native-mod CI job",
)
def test_native_mod_diagnostics_records_timeout_without_output(tmp_path):
    # Warm the interpreter first so the child's start is quick and deterministic;
    # the helper times the child's whole lifetime from communicate(), so a slow
    # cold start would otherwise eat the short timeout before the marker prints.
    subprocess.run([sys.executable, "-c", "pass"], check=True)
    marker = "private-command-output"
    args = [
        sys.executable,
        "-u",
        "-c",
        f"import time; print({marker!r}, flush=True); time.sleep(15)",
    ]
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        run_native_mod_command(
            args, command="test", test_name="sample.test.ts", timeout=2, diagnostics_dir=tmp_path
        )
    # TimeoutExpired.output is bytes on POSIX but str on Windows, even with text=True.
    stdout = exc.value.stdout
    if isinstance(stdout, bytes):
        stdout = stdout.decode()
    assert stdout is not None and marker in stdout
    artifacts = list(tmp_path.glob("*.json"))
    assert len(artifacts) == 1
    contents = artifacts[0].read_text()
    assert marker not in contents
    assert str(tmp_path) not in contents
    payload = json.loads(contents)
    assert payload["event"] == "timeout"
    assert payload["command"] == "test"
    assert payload["test_file"] == "sample.test.ts"
    assert payload["observed_at"] >= payload["started_at"]
    if sys.platform == "linux" and os.path.isdir("/proc"):
        assert payload["processes"] is not None
        assert any(row["pid"] == payload["pid"] for row in payload["processes"])


def test_native_mod_diagnostics_preserves_results(tmp_path):
    diagnostics = tmp_path / "diagnostics"
    result = run_native_mod_command(
        [sys.executable, "-c", "print('done')"],
        command="test",
        test_name="sample.test.ts",
        timeout=5,
        diagnostics_dir=diagnostics,
    )
    assert result.returncode == 0
    assert result.stdout == "done\n"
    assert not diagnostics.exists()


@pytest.mark.skipif(
    not os.environ.get("UCODE_NATIVE_MOD_DIAGNOSTICS"),
    reason="timeout-path test runs only in the native-mod CI job",
)
def test_native_mod_diagnostics_reports_capture_errors(tmp_path, capsys):
    invalid_dir = tmp_path / "file"
    invalid_dir.write_text("not a directory")
    with pytest.raises(subprocess.TimeoutExpired):
        run_native_mod_command(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            command="validate",
            test_name="sample.test.ts",
            timeout=0.2,
            diagnostics_dir=invalid_dir,
        )
    # A capture failure must not fabricate an artifact or swallow the timeout.
    assert "Native mod timeout diagnostics unavailable" in capsys.readouterr().out
    assert invalid_dir.read_text() == "not a directory"
