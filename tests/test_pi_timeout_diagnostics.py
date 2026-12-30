import json
import os
import subprocess
import sys

import pytest

from tests.pi_timeout_diagnostics import run_pi


@pytest.mark.parametrize("outcome", ["success", "timeout"])
def test_pi_lifecycle_is_retained_without_output_or_secrets(tmp_path, monkeypatch, outcome):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("GITHUB_JOB", "e2e-shards")
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "databricks/unity-gateway")
    monkeypatch.setenv("UG_CI_PI_VERSION", "1.8.0")
    env = {
        **os.environ,
        "DATABRICKS_BEARER": "private-token",
        "AI_GATEWAY_REQUEST_TAGS": json.dumps({"ug_ci_case": "a" * 24}),
    }
    command = [
        sys.executable,
        "-c",
        "import time; print('private output', flush=True); time.sleep(30)",
    ]
    if outcome == "success":
        command = [sys.executable, "-c", "print('private output')"]
        result = run_pi(command, env, 2, "gemini", "system.ai.gemini-4-argon")
        assert result.returncode == 0 and "private output" in result.stdout
    else:
        with pytest.raises(subprocess.TimeoutExpired):
            run_pi(command, env, 0.2, "gemini", "system.ai.gemini-4-argon")
    artifact = tmp_path / "pi-launch-diagnostics.jsonl"
    text = artifact.read_text()
    events = [json.loads(line) for line in text.splitlines()]
    assert [event["event"] for event in events] == (
        ["spawn", "exit"] if outcome == "success" else ["spawn", "timeout", "exit"]
    )
    assert all(event["case_id"] == "a" * 24 and event["run_id"] == "12345" for event in events)
    assert all(
        event["run_url"]
        == "https://github.com/databricks/unity-gateway/actions/runs/12345/attempts/2"
        for event in events
    )
    assert all(event["pi_version"] == "1.8.0" and event["job"] == "e2e-shards" for event in events)
    assert all(event["request_id"] is None and event["dispatch"] is None for event in events)
    if outcome == "timeout":
        assert events[1]["process_alive"] is True
    assert "private" not in text


def test_diagnostics_do_not_delay_the_process_timeout(monkeypatch):
    import tests.pi_timeout_diagnostics as diagnostics

    events = []

    class Process:
        pid = 123
        args = ["test-process"]
        killed = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def poll(self):
            return -1 if self.killed else None

        def kill(self):
            self.killed = True

        def wait(self):
            return self.poll()

        def communicate(self, timeout=None):
            if self.killed:
                return "", ""
            assert events == []
            raise subprocess.TimeoutExpired(self.args, timeout)

    monkeypatch.setattr(diagnostics.subprocess_cross_os, "popen", lambda *args, **kwargs: Process())
    monkeypatch.setattr(
        diagnostics, "_record", lambda env, event, *args, **kwargs: events.append(event)
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_pi(["test-process"], {}, 0.1, "gemini", "model")
    assert events == ["spawn", "timeout", "exit"]


def test_pi_e2e_timeout_keeps_redacted_partial_output_and_artifact(tmp_path, monkeypatch, capsys):
    from tests.test_e2e import _run_agent

    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    env = {**os.environ, "DATABRICKS_BEARER": "private-token"}
    command = [
        sys.executable,
        "-c",
        "import time; print('private-token', flush=True); time.sleep(30)",
    ]
    with pytest.raises(subprocess.TimeoutExpired):
        _run_agent(command, env=env, timeout=0.2, pi_case=("gemini", "system.ai.gemini-4-argon"))
    assert "private-token" not in capsys.readouterr().err
    assert (tmp_path / "pi-launch-diagnostics.jsonl").is_file()


@pytest.mark.skipif(os.name != "posix", reason="POSIX process cleanup")
def test_pi_timeout_distinguishes_exited_parent_from_held_pipe(tmp_path, monkeypatch):
    import select
    import signal
    import time

    import tests.pi_timeout_diagnostics as diagnostics

    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    child_pid = tmp_path / "descendant-pid"
    script = (
        "import pathlib, subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(child_pid)!r}).write_text(str(child.pid))\n"
    )
    started = time.monotonic()
    process = subprocess.Popen(
        [sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        assert process.wait(timeout=15) == 0
        assert select.select([process.stdout], [], [], 0)[0] == []
        snapshot = diagnostics._snapshot(started, process)
        diagnostics._record(
            dict(os.environ), "timeout", started, "gemini", "model", process, snapshot=snapshot
        )
        event = json.loads((tmp_path / "pi-launch-diagnostics.jsonl").read_text())
        assert event["process_alive"] is False and event["exit_code"] == 0
    finally:
        if child_pid.exists():
            try:
                os.kill(int(child_pid.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=15)


@pytest.mark.parametrize("outcome", ["success", "timeout"])
def test_pi_diagnostics_write_failure_preserves_result(tmp_path, monkeypatch, outcome):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    (tmp_path / "pi-launch-diagnostics.jsonl").mkdir()
    if outcome == "timeout":
        with pytest.raises(subprocess.TimeoutExpired):
            run_pi(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                dict(os.environ),
                0.2,
                "gemini",
                "model",
            )
    else:
        result = run_pi(
            [sys.executable, "-c", "print('ok')"], dict(os.environ), 2, "gemini", "model"
        )
        assert result.returncode == 0 and result.stdout.strip() == "ok"


def test_pi_spawn_failure_retains_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(OSError):
        run_pi([str(tmp_path / "missing")], dict(os.environ), 1, "gemini", "model")
    events = [
        json.loads(line)
        for line in (tmp_path / "pi-launch-diagnostics.jsonl").read_text().splitlines()
    ]
    assert [event["event"] for event in events] == ["spawn_error"]
    assert events[0]["pid"] is None and events[0]["process_alive"] is None


def test_pi_diagnostics_discard_untrusted_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    env = {
        **os.environ,
        "AI_GATEWAY_REQUEST_TAGS": json.dumps({"ug_ci_case": "private-token"}),
        "GITHUB_RUN_ID": "private-token",
        "GITHUB_JOB": "private-token",
        "GITHUB_SHA": "private-token",
        "UG_CI_PI_VERSION": "private-token",
    }
    run_pi([sys.executable, "-c", "print('ok')"], env, 2, "private-token", "private-token")
    text = (tmp_path / "pi-launch-diagnostics.jsonl").read_text()
    assert "private-token" not in text
    for line in text.splitlines():
        event = json.loads(line)
        assert all(
            event[key] is None
            for key in ("case_id", "family", "model", "run_id", "job", "github_sha", "pi_version")
        )


@pytest.mark.parametrize(
    ("pi_version", "expected_flags"),
    [
        ("0.74.0", ["--no-tools", "--no-extensions", "--no-session"]),
        ("1.11.0", ["--no-tools", "--no-extensions", "--no-mcp", "--no-session"]),
    ],
)
def test_pi_validation_disables_side_effects_before_a_possible_retry(pi_version, expected_flags):
    from tests.pi_timeout_diagnostics import run_pi_validation

    result = run_pi_validation(
        [sys.executable, "-c", "import json, sys; print(json.dumps(sys.argv[1:]))"],
        {**os.environ, "UG_CI_PI_VERSION": pi_version},
        2,
        "gemini",
        "system.ai.gemini-4-neon",
    )
    assert result.returncode == 0
    assert json.loads(result.stdout) == expected_flags


@pytest.mark.parametrize(
    ("pi_version", "passes_no_mcp"),
    [
        ("0.74.0", False),
        ("1.0.3", False),
        ("1.0.4", True),
        ("1.11.0", True),
        ("unknown", True),
    ],
)
def test_pi_validation_passes_no_mcp_only_to_pi_that_accepts_it(pi_version, passes_no_mcp):
    # Pi older than 1.0.4 exits with "Unknown option: --no-mcp" before reaching the model.
    from tests.pi_timeout_diagnostics import pi_validation_flags

    flags = pi_validation_flags(pi_version)
    assert ("--no-mcp" in flags) is passes_no_mcp
    assert {"--no-tools", "--no-extensions", "--no-session"} <= set(flags)


_WORKSPACE_QUOTA_ERROR = (
    '{"error_code":"REQUEST_LIMIT_EXCEEDED","message":"REQUEST_LIMIT_EXCEEDED: '
    'Exceeded workspace input tokens per minute rate limit for databricks-gemini-4-neon."}'
)


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "expected"),
    [
        (1, "", _WORKSPACE_QUOTA_ERROR, True),
        (0, "", _WORKSPACE_QUOTA_ERROR, False),
        (1, "partial output", _WORKSPACE_QUOTA_ERROR, False),
        (1, "", "REQUEST_LIMIT_EXCEEDED", False),
        (1, "", '{"error_code":"REQUEST_LIMIT_EXCEEDED","message":"daily quota"}', False),
        (
            1,
            "",
            '{"error_code":"OTHER","message":"Exceeded workspace input tokens per minute rate limit"}',
            False,
        ),
        (1, "", "[]", False),
        (1, "", '{"error_code":"REQUEST_LIMIT_EXCEEDED","message":null}', False),
    ],
)
def test_only_workspace_input_rate_limit_is_classified_for_retry(
    returncode, stdout, stderr, expected
):
    from tests.pi_timeout_diagnostics import _workspace_input_rate_limited

    result = subprocess.CompletedProcess(["pi"], returncode, stdout, stderr)
    assert _workspace_input_rate_limited(result) is expected
