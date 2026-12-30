import base64
import contextlib
import errno
import io
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import run_integration as runner


def test_version_timeout_records_bounded_metadata_and_keeps_failure(tmp_path):
    probe = {"agent": "codex", "stage": "before-tests"}
    secret = "private-command-output"
    with pytest.raises(RuntimeError, match="exceeded"):
        runner.run_logged_command(
            [sys.executable, "-c", f"import time; print({secret!r}, flush=True); time.sleep(30)"],
            cwd=tmp_path,
            env=os.environ.copy(),
            timeout=2,
            build_log=tmp_path / "install.log",
            redact=lambda value: value.replace(secret, "[redacted]"),
            probe=probe,
        )
    assert probe["phase"] == "command-timeout"
    assert probe["timeout_seconds"] == 2
    assert probe["returncode_before_cleanup"] is None
    assert probe["returncode_after_cleanup"] is not None
    snapshot = probe["process_tree"]
    if os.name == "nt":
        assert snapshot["status"] in {"captured", "timeout", "unavailable"}
        if snapshot["status"] == "captured":
            assert any(process["pid"] == probe["pid"] for process in snapshot["processes"])
    else:
        assert snapshot["status"] == "unsupported-platform"
    assert secret not in json.dumps(probe)
    assert secret not in (tmp_path / "install.log").read_text()


def test_version_snapshot_timeout_is_best_effort():
    snapshot = runner.collect_version_snapshot(
        [sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.1
    )
    assert snapshot == {"status": "timeout"}


def test_version_snapshot_handles_real_command_results():
    captured = runner.collect_version_snapshot(
        [sys.executable, "-c", 'print(\'{"processes":[],"truncated":false}\')'], timeout=10
    )
    assert captured == {"status": "captured", "processes": [], "truncated": False}
    failed = runner.collect_version_snapshot(
        [sys.executable, "-c", "import sys; print('private'); sys.exit(7)"], timeout=10
    )
    assert failed == {"status": "unavailable", "error_type": "CalledProcessError"}


def test_version_probe_reports_pipe_drain_timeout(tmp_path):
    pid_file = tmp_path / "child.pid"
    parent_code = """
import os, pathlib, subprocess, sys
options = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], **options)
pathlib.Path(sys.argv[1]).write_text(str(child.pid))
"""
    probe = {"agent": "codex", "stage": "before-tests"}
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            runner.run_logged_command(
                [sys.executable, "-c", parent_code, str(pid_file)],
                cwd=tmp_path,
                env=os.environ.copy(),
                timeout=5,
                build_log=tmp_path / "install.log",
                redact=lambda value: value,
                probe=probe,
            )
        assert probe["phase"] == "pipe-drain-timeout"
        assert probe["returncode_before_cleanup"] == 0
        assert probe["returncode_after_cleanup"] == 0
    finally:
        if pid_file.is_file():
            with contextlib.suppress(OSError):
                os.kill(int(pid_file.read_text()), signal.SIGTERM)


def test_successful_version_command_redacts_log_and_does_not_capture_timeout(tmp_path):
    probe = {"agent": "codex", "stage": "before-tests"}
    secret = "private-command-output"
    result = runner.run_logged_command(
        [sys.executable, "-c", f"print({secret!r})"],
        cwd=tmp_path,
        env=os.environ.copy(),
        timeout=10,
        build_log=tmp_path / "install.log",
        redact=lambda value: value.replace(secret, "[redacted]"),
        probe=probe,
    )
    assert result == secret
    assert (tmp_path / "install.log").read_text().strip() == "[redacted]"
    assert probe == {"agent": "codex", "stage": "before-tests"}


def test_unsuccessful_version_command_is_not_reported_as_timeout(tmp_path):
    probe = {"agent": "codex", "stage": "before-tests"}
    with pytest.raises(RuntimeError, match="failed"):
        runner.run_logged_command(
            [sys.executable, "-c", "import sys; sys.exit(7)"],
            cwd=tmp_path,
            env=os.environ.copy(),
            timeout=10,
            build_log=tmp_path / "install.log",
            redact=lambda value: value,
            probe=probe,
        )
    assert probe == {"agent": "codex", "stage": "before-tests"}


def windows_live_environment():
    return {"DATABRICKS_BEARER": "bearer"}


def test_isolated_runner_forwards_only_explicit_diagnostic_settings():
    environment = {
        "PATH": "/bin",
        "GITHUB_RUN_ID": "51182383619",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_REPOSITORY": "databricks/unity-gateway",
        "GITHUB_JOB": "harness-latest",
        "GITHUB_SHA": "be7180b397522f678d29d5b30cb950412358fac9",
        "GITHUB_TOKEN": "private-token",
        "UG_UIA_BASELINE_SAMPLE": "1",
        "UG_UIA_PROBE_ASSEMBLY": "C:/probe.dll",
        "UG_MODEL_LEDGER": "smart",
        "UG_INTEGRATION_OLD_CODEX_BIN_DIR": "/old/bin",
        "UG_INTEGRATION_NPM_CACHE": "/public-npm-cache",
        "NPM_CONFIG_CACHE": "/agent-installer-cache",
        "DATABRICKS_BEARER": "secret",
        "UNRELATED_SETTING": "private",
    }
    assert runner.isolated_base_environment(environment) == {
        "PATH": "/bin",
        "GITHUB_RUN_ID": "51182383619",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_REPOSITORY": "databricks/unity-gateway",
        "GITHUB_JOB": "harness-latest",
        "GITHUB_SHA": "be7180b397522f678d29d5b30cb950412358fac9",
        "UG_UIA_BASELINE_SAMPLE": "1",
        "UG_UIA_PROBE_ASSEMBLY": "C:/probe.dll",
        "UG_MODEL_LEDGER": "smart",
        "UG_INTEGRATION_OLD_CODEX_BIN_DIR": "/old/bin",
        "UG_INTEGRATION_NPM_CACHE": "/public-npm-cache",
    }


def test_old_codex_selection_is_confined_to_one_session(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent / "integration"))
    from tests.integration import conftest as integration_fixtures
    from tests.integration.utils.harness import UserSession

    old_dir, new_dir = tmp_path / "old", tmp_path / "new"
    old_dir.mkdir()
    new_dir.mkdir()
    executable = "codex.cmd" if os.name == "nt" else "codex"
    for directory in (old_dir, new_dir):
        path = directory / executable
        path.write_text("placeholder")
        path.chmod(0o755)
    project = tmp_path / "projects"
    project.mkdir()
    one = UserSession(tmp_path / "one", project, tmp_path / "ug", tmp_path / "artifacts-one")
    project_two = tmp_path / "projects-two"
    project_two.mkdir()
    other = UserSession(tmp_path / "two", project_two, tmp_path / "ug", tmp_path / "artifacts-two")
    one.env["PATH"] = other.env["PATH"] = str(new_dir)
    monkeypatch.setenv("UG_MODEL_LEDGER", "smart")
    monkeypatch.setenv("UG_INTEGRATION_OLD_CODEX_BIN_DIR", str(old_dir))
    selected = integration_fixtures.version_aware_codex_session.__wrapped__(one)
    assert selected.which("codex").resolve() == (old_dir / executable).resolve()
    assert other.which("codex").resolve() == (new_dir / executable).resolve()
    monkeypatch.delenv("UG_INTEGRATION_OLD_CODEX_BIN_DIR")
    with pytest.raises(AssertionError, match="old Codex"):
        integration_fixtures.version_aware_codex_session.__wrapped__(other)
    monkeypatch.delenv("UG_MODEL_LEDGER")
    assert (
        integration_fixtures.version_aware_codex_session.__wrapped__(other).which("codex").resolve()
        == (new_dir / executable).resolve()
    )


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_windows_desktop_session_records_sandbox_selection_on_teardown(
    tmp_path, monkeypatch, outcome
):
    monkeypatch.syspath_prepend(str(Path(__file__).parent / "integration"))
    from tests.integration import conftest as integration_fixtures

    # Teardown removes the real file with sudo when the machine has one.
    monkeypatch.setattr(integration_fixtures, "UNITY_GATEWAY_POLICY_PATH", tmp_path / "policy.json")

    monkeypatch.setenv("UG_INTEGRATION_RUN_DIR", str(tmp_path))
    monkeypatch.delenv("UG_MODEL_LEDGER", raising=False)
    node = SimpleNamespace(
        name="desktop", get_closest_marker=lambda marker: marker == "windows_desktop"
    )
    fixture = integration_fixtures.session.__wrapped__(SimpleNamespace(node=node), tmp_path / "ug")
    session = next(fixture)
    log = session.home / ".codex" / ".sandbox" / "sandbox.2026-11-25.log"
    log.parent.mkdir(parents=True)
    line = "[2026-11-25 12:34:56.789 codex.exe] Windows sandbox selection: disabled"
    log.write_text(line + "\n", encoding="utf-8")
    if outcome == "failure":
        with pytest.raises(RuntimeError, match="case failed"):
            fixture.throw(RuntimeError("case failed"))
    else:
        with pytest.raises(StopIteration):
            next(fixture)
    evidence = json.loads((session.artifacts / "windows-sandbox-selection.json").read_text())
    assert evidence == {"lines": [line]}
    proxy = json.loads((session.artifacts / "windows-mcp-proxy-diagnostics.json").read_text())
    assert proxy == {"log_count": 0, "events": []}
    provisioning = json.loads((session.artifacts / "windows-sandbox-provisioning.json").read_text())
    assert provisioning["before"]["config"]["exists"] is False
    assert provisioning["after"]["marker"]["exists"] is False


def test_staging_session_ledger_uses_staging_workspace(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent / "integration"))
    from tests.integration import conftest as integration_fixtures

    # Teardown removes the real file with sudo when the machine has one.
    monkeypatch.setattr(integration_fixtures, "UNITY_GATEWAY_POLICY_PATH", tmp_path / "policy.json")

    monkeypatch.setenv("UG_INTEGRATION_RUN_DIR", str(tmp_path))
    monkeypatch.setenv("UG_MODEL_LEDGER", "staging")
    monkeypatch.setenv("UG_INTEGRATION_CLAUDE_PROVIDER_MODEL", "claude-haiku-4-5-20251001")
    node = SimpleNamespace(name="case", get_closest_marker=lambda marker: False)
    fixture = integration_fixtures.session.__wrapped__(SimpleNamespace(node=node), tmp_path / "ug")
    session = next(fixture)
    path = session.home / ".claude/projects/session.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2026-11-25T00:00:01Z",
                "message": {
                    "id": "response",
                    "model": "claude-haiku-4-5-20251001",
                    "usage": {"input_tokens": 3, "output_tokens": 1},
                },
            }
        )
        + "\n"
    )
    with pytest.raises(StopIteration):
        next(fixture)
    result = json.loads((session.artifacts / "model-ledger.json").read_text())
    assert result["responses"][0]["workspace"] == "staging"


def test_secrets_are_redacted_from_build_output():
    output = "failed for bearer-a with token-b and token-c"

    assert (
        runner.redact_secrets(output, ("bearer-a", "token-b", "token-c"))
        == "failed for <redacted> with <redacted> and <redacted>"
    )


def test_copilot_app_login_values_are_redacted_with_the_login():
    raw = json.dumps(
        {"token": "tok-a", "login": "name-b", "account_id": "id-c", "host": "github.com"}
    )

    assert runner.copilot_app_login_values(raw) == ["tok-a", "name-b", "id-c"]
    assert runner.copilot_app_login_values("") == []
    assert runner.copilot_app_login_values("not json") == []
    assert runner.copilot_app_login_values("[1]") == []


def test_m2m_token_uses_workspace_client_credentials(monkeypatch):
    def token_response(request, timeout):
        assert request.full_url == "https://workspace.example/oidc/v1/token"
        assert request.data == b"grant_type=client_credentials&scope=all-apis"
        assert request.get_header("Authorization") == (
            "Basic " + base64.b64encode(b"client:secret").decode()
        )
        assert timeout == 30
        return io.BytesIO(b'{"access_token":"workspace-token"}')

    monkeypatch.setattr(runner.urllib.request, "urlopen", token_response)

    assert runner.mint_m2m_token("https://workspace.example/", "client", "secret") == (
        "workspace-token"
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            '{"error":"invalid_client","error_description":"secret"}',
            '{"error":"invalid_client","error_description":"<redacted>"}',
        ),
        (
            "<html>IP access denied; secret; Y2xpZW50OnNlY3JldA==</html>",
            "<html>IP access denied; <redacted>; <redacted></html>",
        ),
    ],
)
def test_m2m_token_reports_http_error_without_credentials(monkeypatch, body, expected):
    def denied(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 403, "Forbidden", {}, io.BytesIO(body.encode())
        )

    monkeypatch.setattr(runner.urllib.request, "urlopen", denied)

    with pytest.raises(RuntimeError, match="HTTP 403") as error:
        runner.mint_m2m_token("https://workspace.example", "service-principal-id", "secret")

    assert "https://workspace.example/oidc/v1/token" in str(error.value)
    assert "after 1 attempt(s): HTTPError (HTTP 403)" in str(error.value)
    if body.startswith("{"):
        assert "OAuth invalid_client" in str(error.value)
    assert expected not in str(error.value)
    assert "secret" not in str(error.value)
    assert "Y2xpZW50OnNlY3JldA==" not in str(error.value)


def test_m2m_token_omits_long_untrusted_error_body(monkeypatch):
    secret = "sensitive-client-secret"
    body = "x" * 1990 + secret + "x" * 2000

    def denied(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 403, "Forbidden", {}, io.BytesIO(body.encode())
        )

    monkeypatch.setattr(runner.urllib.request, "urlopen", denied)

    with pytest.raises(RuntimeError) as error:
        runner.mint_m2m_token("https://workspace.example", "client", secret)

    assert "sensitive-client-secret" not in str(error.value)
    assert "x" * 100 not in str(error.value)
    assert "HTTP 403" in str(error.value)


def test_headless_only_selects_exact_nodes_for_requested_agents(tmp_path):
    assert runner.integration_test_targets(
        tmp_path,
        ["claude", "codex"],
        platform_name="nt",
        desktop_app=False,
        installation_only=False,
        headless_only=True,
    ) == [
        f"{tmp_path / 'test_ug_claude_headless.py'}::test_ug_claude_headless_prompt_argument",
        f"{tmp_path / 'test_ug_codex_headless.py'}::test_ug_codex_headless_prompt_argument",
    ]


def test_runner_excludes_advisory_cases_unless_selected():
    base = ["--claude-version", "2.1.290"]
    plain = {
        "UCODE_TEST_WORKSPACE": "https://example.invalid",
        "DATABRICKS_BEARER": "bearer",
    }
    # Lane markers and the -m-less default gain the exclusion; no env is involved.
    args = runner.arguments(base + ["--", "-m", "live and claude"], environment=plain)
    assert args.pytest_args == ["-m", "live and claude and not advisory"]
    args = runner.arguments(base, environment=plain)
    assert args.pytest_args == ["-m", "live and not advisory"]
    # The installation composition keeps its grouping.
    args = runner.arguments(
        base + ["--installation-only", "--", "-m", "installation"], environment=plain
    )
    assert args.pytest_args == ["-m", "installation and (installation) and not advisory"]
    # An expression that names the marker — whole words only — selects as-is.
    args = runner.arguments(base + ["--", "-m", "live and claude and advisory"], environment=plain)
    assert args.pytest_args == ["-m", "live and claude and advisory"]
    args = runner.arguments(base + ["--", "-m", "advisory"], environment=plain)
    assert args.pytest_args == ["-m", "advisory"]
    args = runner.arguments(
        base + ["--", "-m", "live and claude and not advisory"], environment=plain
    )
    assert args.pytest_args == ["-m", "live and claude and not advisory"]
    # Marker-like names do not count as selecting it.
    args = runner.arguments(
        base + ["--", "-m", "live and claude and advisory_x"], environment=plain
    )
    assert args.pytest_args == ["-m", "live and claude and advisory_x and not advisory"]
    # A top-level `or` is grouped so the exclusion covers the whole expression.
    args = runner.arguments(base + ["--", "-m", "live or smoke"], environment=plain)
    assert args.pytest_args == ["-m", "(live or smoke) and not advisory"]
    # harness-latest names the marker to keep the quarantined toggles.
    args = runner.arguments(
        base + ["--", "-m", "harness_latest and (managed_fixture or advisory)"], environment=plain
    )
    assert args.pytest_args == ["-m", "harness_latest and (managed_fixture or advisory)"]


def test_copilot_headless_target_and_exact_version(tmp_path):
    assert runner.integration_test_targets(
        tmp_path,
        ["copilot"],
        platform_name="posix",
        desktop_app=False,
        installation_only=False,
        headless_only=True,
    ) == [
        f"{tmp_path / 'test_ug_copilot_headless.py'}::test_ug_copilot_headless_completes_file_task"
    ]
    args = runner.arguments(["--copilot-version", "1.0.106", "--installation-only"], environment={})
    assert args.copilot_version == "1.0.106"


def test_antigravity_build_selects_its_headless_node_and_version(tmp_path):
    assert runner.integration_test_targets(
        tmp_path,
        ["antigravity"],
        platform_name="posix",
        desktop_app=False,
        installation_only=False,
        headless_only=True,
    ) == [
        f"{tmp_path / 'test_ug_antigravity_headless.py'}"
        "::test_ug_antigravity_headless_completes_file_task"
    ]
    args = runner.arguments(
        ["--antigravity-build", "1.4.9-4962164969177088", "--installation-only"], environment={}
    )
    assert args.antigravity_build == "1.4.9-4962164969177088"
    assert args.antigravity_version == "1.4.9"


@pytest.mark.parametrize("build", ["1.4.9", "latest", "1.4.9-abc", "v1.4.9-1"])
def test_antigravity_build_must_be_exact(build):
    with pytest.raises(SystemExit):
        runner.arguments(["--antigravity-build", build, "--installation-only"], environment={})


@pytest.mark.parametrize(
    ("system", "machine", "path"),
    [
        ("linux", "x86_64", "linux-x64/cli_linux_x64.tar.gz"),
        ("linux", "aarch64", "linux-arm/cli_linux_arm64.tar.gz"),
        ("darwin", "arm64", "darwin-arm/cli_mac_arm64.tar.gz"),
    ],
)
def test_antigravity_archive_url_matches_googles_release_layout(system, machine, path):
    # Captured from the release manifests for 1.4.9.
    assert runner.antigravity_archive_url("1.4.9-4962164969177088", system, machine) == (
        "https://storage.googleapis.com/antigravity-public/antigravity-cli/"
        f"1.4.9-4962164969177088/{path}"
    )


def _archive(tmp_path, member_name="antigravity"):
    import io
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        data = b"#!/bin/sh\necho 1.4.9\n"
        info = tarfile.TarInfo(member_name)
        info.size = len(data)
        bundle.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _serve(monkeypatch, payload):
    import io

    monkeypatch.setattr(runner.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(payload))
    monkeypatch.setattr(runner.sys, "platform", "linux")
    monkeypatch.setattr(runner.platform, "machine", lambda: "x86_64")


def test_antigravity_install_checks_the_pinned_sha512_before_extracting(tmp_path, monkeypatch):
    import hashlib

    payload = _archive(tmp_path)
    _serve(monkeypatch, payload)
    digest = hashlib.sha512(payload).hexdigest()

    installed = runner.install_native_agent(
        "antigravity", "1.4.9-4962164969177088", tmp_path / "bin", sha512=digest
    )

    assert installed["sha512"] == digest
    assert (tmp_path / "bin/agy").read_bytes().startswith(b"#!/bin/sh")


def test_antigravity_install_rejects_a_swapped_archive(tmp_path, monkeypatch):
    # The real pinned digest cannot match this stand-in archive.
    _serve(monkeypatch, _archive(tmp_path))

    with pytest.raises(RuntimeError, match="expected 1431a409"):
        runner.install_native_agent("antigravity", "1.5.4-5037094733742080", tmp_path / "bin")

    assert not (tmp_path / "bin/agy").exists()


def test_antigravity_install_reports_a_missing_binary(tmp_path, monkeypatch):
    import hashlib

    payload = _archive(tmp_path, member_name="other")
    _serve(monkeypatch, payload)

    with pytest.raises(RuntimeError, match="has no antigravity binary"):
        runner.install_native_agent(
            "antigravity",
            "1.4.9-4962164969177088",
            tmp_path / "bin",
            sha512=hashlib.sha512(payload).hexdigest(),
        )


def test_antigravity_unpinned_build_needs_an_explicit_sha512():
    with pytest.raises(RuntimeError, match="--antigravity-sha512"):
        runner.antigravity_expected_sha512("1.5.0-1", "linux", "x86_64")
    assert runner.antigravity_expected_sha512("1.5.0-1", "linux", "x86_64", "AB" * 64) == (
        "ab" * 64
    )


def test_antigravity_has_no_windows_build():
    with pytest.raises(RuntimeError, match="No Antigravity CLI build"):
        runner.antigravity_archive_url("1.4.9-4962164969177088", "win32", "AMD64")


def test_vscode_version_is_exact_and_needs_a_pinned_copilot(capsys):
    args = runner.arguments(
        ["--copilot-version", "1.0.106", "--vscode-version", "1.144.0", "--installation-only"],
        environment={},
    )
    assert args.vscode_version == "1.144.0"
    for version in ("1.144", "latest", "v1.144.0", "1.144.0-insider"):
        with pytest.raises(SystemExit):
            runner.arguments(
                [
                    "--copilot-version",
                    "1.0.106",
                    "--vscode-version",
                    version,
                    "--installation-only",
                ],
                environment={},
            )
    capsys.readouterr()
    with pytest.raises(SystemExit):
        runner.arguments(["--vscode-version", "1.144.0", "--installation-only"], environment={})
    assert "--vscode-version requires --copilot-version" in capsys.readouterr().err


def test_vscode_has_no_headless_journey():
    with pytest.raises(SystemExit):
        runner.arguments(
            ["--copilot-version", "1.0.106", "--vscode-version", "1.144.0", "--headless-only"],
            environment={"DATABRICKS_BEARER": "bearer", "UCODE_TEST_WORKSPACE": "https://x"},
        )


def test_vscode_archive_url_matches_the_update_service_layout():
    assert runner.vscode_archive_url("1.144.0", "linux", "x86_64") == (
        "https://update.code.visualstudio.com/1.144.0/linux-x64/stable"
    )
    assert runner.vscode_archive_url("1.144.0", "win32", "AMD64") == (
        "https://update.code.visualstudio.com/1.144.0/win32-x64-archive/stable"
    )
    for system, machine in (("darwin", "arm64"), ("linux", "aarch64")):
        with pytest.raises(RuntimeError, match="No pinned VS Code archive"):
            runner.vscode_archive_url("1.144.0", system, machine)


def _vscode_archive(*, copilot=True):
    import io
    import json
    import tarfile

    buffer = io.BytesIO()
    files = {"VSCode-linux-x64/bin/code": b"#!/bin/sh\necho 1.144.0\n"}
    if copilot:
        # The real file is UTF-8 with localized text, not the Windows code page.
        files["VSCode-linux-x64/resources/app/extensions/copilot/package.json"] = json.dumps(
            {"version": "0.72.0", "description": "\u0440\u0443\u0441\u0441\u043a\u0438\u0439"},
            ensure_ascii=False,
        ).encode("utf-8")
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            bundle.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def test_vscode_install_checks_the_pinned_sha256_and_reports_copilot_chat(tmp_path, monkeypatch):
    import hashlib

    payload = _vscode_archive()
    _serve(monkeypatch, payload)
    digest = hashlib.sha256(payload).hexdigest()

    installed = runner.install_vscode("1.144.0", tmp_path / "vscode", sha256=digest)

    assert installed["sha256"] == digest
    assert installed["copilot_chat"] == "0.72.0"
    assert installed["path"] == str(tmp_path / "vscode/VSCode-linux-x64/bin/code")
    assert not (tmp_path / "vscode/vscode.tar.gz").exists()


def test_vscode_windows_install_finds_code_cmd_and_the_versioned_copilot_chat(
    tmp_path, monkeypatch
):
    import hashlib
    import io
    import json
    import zipfile

    buffer = io.BytesIO()
    # The Windows archive is flat, with the app under a folder named for the build's commit.
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("Code.exe", b"MZ")
        bundle.writestr("bin/code.cmd", b"@echo off")
        bundle.writestr(
            "2c33b50b16/resources/app/extensions/copilot/package.json",
            json.dumps(
                {"version": "0.72.0", "description": "\u0440\u0443\u0441"}, ensure_ascii=False
            ),
        )
    payload = buffer.getvalue()
    _serve(monkeypatch, payload)
    monkeypatch.setattr(runner.sys, "platform", "win32")
    monkeypatch.setattr(runner.platform, "machine", lambda: "AMD64")

    installed = runner.install_vscode(
        "1.144.0", tmp_path / "vscode", sha256=hashlib.sha256(payload).hexdigest()
    )

    assert installed["path"] == str(tmp_path / "vscode/VSCode-win32-x64/bin/code.cmd")
    assert installed["copilot_chat"] == "0.72.0"
    assert (tmp_path / "vscode/VSCode-win32-x64/Code.exe").is_file()


def test_vscode_install_rejects_a_swapped_archive(tmp_path, monkeypatch):
    # The real pinned digest cannot match this stand-in archive.
    _serve(monkeypatch, _vscode_archive())

    with pytest.raises(RuntimeError, match="expected 6fd8b146"):
        runner.install_vscode("1.147.0", tmp_path / "vscode")

    assert not (tmp_path / "vscode/VSCode-linux-x64").exists()


def test_vscode_install_requires_the_bundled_copilot_chat(tmp_path, monkeypatch):
    import hashlib

    payload = _vscode_archive(copilot=False)
    _serve(monkeypatch, payload)

    with pytest.raises(RuntimeError, match="bundles no Copilot Chat"):
        runner.install_vscode(
            "1.144.0", tmp_path / "vscode", sha256=hashlib.sha256(payload).hexdigest()
        )


def test_vscode_unpinned_version_needs_an_explicit_sha256():
    with pytest.raises(RuntimeError, match="--vscode-sha256"):
        runner.vscode_expected_sha256("1.145.0", "linux", "x86_64")
    assert runner.vscode_expected_sha256("1.145.0", "linux", "x86_64", "AB" * 32) == "ab" * 32


def test_vscode_version_output_is_its_first_line():
    assert runner.agent_version_output("vscode", "1.144.0\n2c33b50b\nx64\n") == "1.144.0"


def test_bedrock_defaults_use_service_credential_fixtures_and_frontier_models():
    args = runner.arguments(["--claude-version", "2.1.290", "--installation-only"], environment={})

    assert args.claude_bedrock_provider == "main.ucode.ci_bedrock_runtime_svc_cred_filtered_models"
    assert (
        args.claude_bedrock_allow_all_provider
        == "main.ucode.ci_bedrock_runtime_svc_cred_all_models"
    )
    assert args.claude_bedrock_allow_all_model == "us.anthropic.claude-sonnet-5-5"
    assert args.claude_bedrock_mantle_provider == "main.ucode.ci_bedrock_mantle_svc_cred_claude"
    assert args.claude_bedrock_mantle_model == "anthropic.claude-opus-5-5"
    assert (
        args.codex_bedrock_runtime_provider == "main.ucode.ci_bedrock_runtime_svc_cred_all_models"
    )
    assert args.codex_bedrock_runtime_model == "us.openai.gpt-5.6-terra"
    assert args.codex_bedrock_mantle_provider == "main.ucode.ci_bedrock_mantle_svc_cred_gpt"
    assert args.codex_bedrock_mantle_model == "openai.gpt-5.6-terra"


def test_copilot_version_output_matches_the_pinned_version():
    output = "GitHub Copilot CLI 1.0.106.\nRun 'copilot update' to check for updates.\n"
    assert runner.agent_version_output("copilot", output) == "GitHub Copilot CLI 1.0.106"
    assert runner.agent_version_output("codex", "codex-cli 0.154.0") == "codex-cli 0.154.0"


def test_desktop_app_flag_keeps_its_old_macos_name():
    # /integration-test runs the default branch's workflow, which may still pass the old name.
    for flag in ("--desktop-app", "--macos-desktop"):
        argv = ["--codex-version", "0.154.0", flag, "--workspace", "https://example.test"]
        assert runner.arguments(argv, environment=windows_live_environment()).desktop_app


def test_live_runs_select_every_module_except_unsupported_and_desktop_ones(tmp_path):
    (tmp_path / "test_headless.py").write_text("import json\n")
    (tmp_path / "test_tui.py").write_text("from utils.terminal import AgentTerminal\n")
    (tmp_path / "test_ug_claude_tracing.py").write_text("import json\n")
    (tmp_path / "test_ug_codex_desktop_macos.py").write_text("import json\n")
    (tmp_path / "test_ug_codex_desktop_windows.py").write_text("import json\n")
    (tmp_path / "test_ug_copilot_app.py").write_text("import json\n")

    assert runner.integration_test_targets(
        tmp_path,
        ["claude"],
        platform_name="nt",
        desktop_app=False,
        installation_only=False,
        headless_only=False,
    ) == [
        str(tmp_path / "test_headless.py"),
        str(tmp_path / "test_tui.py"),
        *(f"--deselect={node}" for node in sorted(runner.WINDOWS_UNSUPPORTED_NODES)),
    ]
    assert runner.integration_test_targets(
        tmp_path,
        ["claude"],
        platform_name="posix",
        desktop_app=False,
        installation_only=False,
        headless_only=False,
    ) == [
        str(tmp_path),
        f"--ignore={tmp_path / 'test_ug_codex_desktop_macos.py'}",
        f"--ignore={tmp_path / 'test_ug_codex_desktop_windows.py'}",
        f"--ignore={tmp_path / 'test_ug_copilot_app.py'}",
    ]
    assert runner.integration_test_targets(
        tmp_path,
        ["codex"],
        platform_name="posix",
        desktop_app=True,
        installation_only=False,
        headless_only=False,
    ) == [str(tmp_path)]
    # The desktop job's marker then picks this platform's journey.
    assert runner.integration_test_targets(
        tmp_path,
        ["codex"],
        platform_name="nt",
        desktop_app=True,
        installation_only=False,
        headless_only=False,
    ) == [
        str(tmp_path / "test_headless.py"),
        str(tmp_path / "test_tui.py"),
        str(tmp_path / "test_ug_codex_desktop_macos.py"),
        str(tmp_path / "test_ug_codex_desktop_windows.py"),
        str(tmp_path / "test_ug_copilot_app.py"),
        *(f"--deselect={node}" for node in sorted(runner.WINDOWS_UNSUPPORTED_NODES)),
    ]


def test_headless_only_is_mutually_exclusive_with_installation_only():
    with pytest.raises(SystemExit):
        runner.arguments(
            [
                "--claude-version",
                "2.1.268",
                "--installation-only",
                "--headless-only",
            ],
            platform_name="nt",
            environment={},
        )


@pytest.mark.parametrize(
    ("arguments", "environment"),
    [
        (["--headless-only"], windows_live_environment()),
        (["--headless-only", "--workspace", "https://example.test"], {}),
    ],
)
def test_headless_only_requires_live_workspace_and_auth(arguments, environment):
    with pytest.raises(SystemExit):
        runner.arguments(
            ["--claude-version", "2.1.268", *arguments],
            platform_name="nt",
            environment=environment,
        )


def test_headless_only_is_allowed_on_windows_with_live_workspace_and_auth():
    args = runner.arguments(
        [
            "--claude-version",
            "2.1.268",
            "--headless-only",
            "--workspace",
            "https://example.test",
        ],
        platform_name="nt",
        environment=windows_live_environment(),
    )

    assert args.headless_only is True
    assert args.installation_only is False
    assert args.pytest_args == ["-m", "live and not advisory"]


def test_windows_policy_paths_match_pinned_agent_locations():
    paths = runner.managed_policy_paths(
        ["claude", "codex"],
        {"PROGRAMDATA": "C:/ProgramData", "PROGRAMFILES": "C:/Program Files"},
        platform_name="nt",
        system_platform="win32",
    )

    assert paths == (
        Path("C:/ProgramData/UnityGateway/managed-settings.json"),
        Path("C:/ProgramData/OpenAI/Codex/requirements.toml"),
        Path("C:/ProgramData/OpenAI/Codex/config.toml"),
        Path("C:/Program Files/ClaudeCode/managed-settings.json"),
    )


@pytest.mark.parametrize(
    ("system_platform", "claude_path"),
    [
        ("linux", "/etc/claude-code/managed-settings.json"),
        ("darwin", "/Library/Application Support/ClaudeCode/managed-settings.json"),
    ],
)
def test_posix_policy_paths_include_the_installed_workspace_policy(system_platform, claude_path):
    paths = runner.managed_policy_paths(
        ["claude", "codex"], {}, platform_name="posix", system_platform=system_platform
    )

    assert paths == (
        Path("/etc/unitygateway/managed-settings.json"),
        Path("/etc/codex/managed_config.toml"),
        Path("/etc/codex/requirements.toml"),
        Path(claude_path),
    )


def test_windows_policy_preflight_fails_closed_without_required_roots():
    with pytest.raises(RuntimeError, match="PROGRAMDATA"):
        runner.managed_policy_paths(["codex"], {}, platform_name="nt", system_platform="win32")


@pytest.mark.parametrize("status", [401, 403])
def test_m2m_auth_rejection_is_not_retried(monkeypatch, status):
    calls = []

    def denied(request, timeout):
        calls.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, status, "secret-token", {}, None)

    monkeypatch.setattr(runner.urllib.request, "urlopen", denied)
    with pytest.raises(RuntimeError) as error:
        runner.mint_m2m_token("https://workspace.example", "client", "secret")
    assert len(calls) == 1 and f"HTTP {status}" in str(error.value)
    assert "1 attempt(s)" in str(error.value) and "secret-token" not in str(error.value)


def test_m2m_transport_exhaustion_is_redacted(monkeypatch):
    calls = []

    def dropped(request, timeout):
        calls.append(request.full_url)
        raise urllib.error.URLError(ConnectionResetError("secret-token"))

    monkeypatch.setattr(runner.urllib.request, "urlopen", dropped)
    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    with pytest.raises(RuntimeError) as error:
        runner.mint_m2m_token("https://workspace.example", "client", "secret")
    assert len(calls) == 3 and "3 attempt(s)" in str(error.value)
    assert "URLError" in str(error.value) and "secret-token" not in str(error.value)


@pytest.mark.parametrize("status", [502, 503, 504])
def test_m2m_retries_transient_gateway_statuses(monkeypatch, status):
    calls = []

    def response(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise urllib.error.HTTPError(request.full_url, status, "error", {}, None)
        return io.BytesIO(b'{"access_token":"token"}')

    monkeypatch.setattr(runner.urllib.request, "urlopen", response)
    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    assert runner.mint_m2m_token("https://workspace.example", "client", "secret") == "token"
    assert len(calls) == 2


@pytest.mark.parametrize("wrapped", [True, False])
def test_m2m_certificate_verification_failure_is_not_retried(monkeypatch, wrapped):
    calls = []

    def denied(request, timeout):
        calls.append(request.full_url)
        error = ssl.SSLCertVerificationError("secret")
        raise urllib.error.URLError(error) if wrapped else error

    monkeypatch.setattr(runner.urllib.request, "urlopen", denied)
    with pytest.raises(RuntimeError) as error:
        runner.mint_m2m_token("https://workspace.example", "client", "secret")
    assert len(calls) == 1 and "1 attempt(s)" in str(error.value)
    assert "secret" not in str(error.value)


def test_m2m_retries_a_truncated_response_without_logging_its_contents(monkeypatch):
    calls = []

    def response(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise runner.http.client.IncompleteRead(b"secret-token")
        return io.BytesIO(b'{"access_token":"token"}')

    monkeypatch.setattr(runner.urllib.request, "urlopen", response)
    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    assert runner.mint_m2m_token("https://workspace.example", "client", "secret") == "token"
    assert len(calls) == 2


def test_m2m_non_transport_url_error_is_not_retried(monkeypatch):
    calls = []

    def invalid(request, timeout):
        calls.append(request.full_url)
        raise urllib.error.URLError("invalid URL containing secret")

    monkeypatch.setattr(runner.urllib.request, "urlopen", invalid)
    with pytest.raises(RuntimeError) as error:
        runner.mint_m2m_token("https://workspace.example", "client", "secret")
    assert len(calls) == 1 and "1 attempt(s)" in str(error.value)
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("dns_error", [socket.EAI_NONAME, socket.EAI_AGAIN])
def test_m2m_retries_only_temporary_dns_failures(monkeypatch, dns_error):
    calls = []

    def response(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise urllib.error.URLError(socket.gaierror(dns_error, "DNS failure"))
        return io.BytesIO(b'{"access_token":"token"}')

    monkeypatch.setattr(runner.urllib.request, "urlopen", response)
    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    assert runner.mint_m2m_token("https://workspace.example", "client", "secret") == "token"
    assert len(calls) == 2


def test_m2m_permanent_dns_failure_is_not_retried(monkeypatch):
    calls = []

    def response(request, timeout):
        calls.append(request.full_url)
        raise urllib.error.URLError(socket.gaierror(socket.EAI_FAIL, "DNS failure"))

    monkeypatch.setattr(runner.urllib.request, "urlopen", response)
    with pytest.raises(RuntimeError, match="1 attempt"):
        runner.mint_m2m_token("https://workspace.example", "client", "secret")
    assert len(calls) == 1


def test_m2m_retries_unreachable_network(monkeypatch):
    calls = []

    def response(request, timeout):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise OSError(errno.ENETUNREACH, "network unreachable")
        return io.BytesIO(b'{"access_token":"token"}')

    monkeypatch.setattr(runner.urllib.request, "urlopen", response)
    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    assert runner.mint_m2m_token("https://workspace.example", "client", "secret") == "token"
    assert len(calls) == 2


def test_m2m_oauth_diagnostic_omits_untrusted_body_and_url_credentials(monkeypatch):
    def denied(request, timeout):
        body = json.dumps(
            {
                "error": "invalid_client",
                "error_description": "arbitrary-access-token",
                "access_token": "arbitrary-access-token",
            }
        ).encode()
        raise urllib.error.HTTPError(request.full_url, 401, "secret", {}, io.BytesIO(body))

    monkeypatch.setattr(runner.urllib.request, "urlopen", denied)
    with pytest.raises(RuntimeError) as error:
        runner.mint_m2m_token(
            "https://url-user:url-password@workspace.example/?query-secret",
            "service-principal-id",
            "secret",
        )
    message = str(error.value)
    assert "workspace.example" in message and "OAuth invalid_client" in message
    assert "url-user" not in message and "url-password" not in message
    assert "query-secret" not in message and "arbitrary-access-token" not in message


def test_m2m_oauth_diagnostic_omits_unknown_error_name(monkeypatch):
    def denied(request, timeout):
        body = b'{"error":"arbitrary-access-token"}'
        raise urllib.error.HTTPError(request.full_url, 401, "bad", {}, io.BytesIO(body))

    monkeypatch.setattr(runner.urllib.request, "urlopen", denied)
    with pytest.raises(RuntimeError) as error:
        runner.mint_m2m_token("https://workspace.example", "client", "secret")
    assert "HTTP 401" in str(error.value) and "arbitrary-access-token" not in str(error.value)


@pytest.mark.parametrize("status", [429, 500])
def test_m2m_non_retryable_http_status_fails_immediately(monkeypatch, status):
    calls = []

    def denied(request, timeout):
        calls.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, status, "secret", {}, None)

    monkeypatch.setattr(runner.urllib.request, "urlopen", denied)
    with pytest.raises(RuntimeError) as error:
        runner.mint_m2m_token("https://workspace.example", "service-principal-id", "secret")
    assert len(calls) == 1 and f"HTTP {status}" in str(error.value)
    assert "1 attempt(s)" in str(error.value) and "secret" not in str(error.value)


def test_m2m_oauth_error_body_read_failure_is_sanitized(monkeypatch):
    class DroppedBody(io.BytesIO):
        def read(self, size=-1):
            raise runner.http.client.IncompleteRead(b"arbitrary-access-token")

    def denied(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "bad", {}, DroppedBody())

    monkeypatch.setattr(runner.urllib.request, "urlopen", denied)
    with pytest.raises(RuntimeError) as error:
        runner.mint_m2m_token("https://workspace.example", "service-principal-id", "secret")
    assert "HTTP 401" in str(error.value)
    assert "arbitrary-access-token" not in str(error.value)


# --- The flaky-run selection: exact node ids instead of a lane marker -----------------------


def test_selected_test_ids_reads_repo_relative_ids(tmp_path):
    suite = Path(runner.ROOT) / "tests/integration"
    ids = tmp_path / "ids.txt"
    ids.write_text(
        "tests/integration/test_installation.py::test_a\n"
        "tests/integration/test_ug_x.py::TestK::test_b[param]\n\n"
    )
    assert runner.selected_test_ids(ids, suite) == [
        f"{suite.resolve() / 'test_installation.py'}::test_a",
        f"{suite.resolve() / 'test_ug_x.py'}::TestK::test_b[param]",
    ]


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("src/ucode/cli.py::test_a\n", "outside"),
        ("tests/integration/test_ug_x.py\n", "outside"),  # a path without a node is not an id
        ("", "No tests selected"),
    ],
)  # fmt: skip
def test_selected_test_ids_rejects_ids_the_suite_cannot_run(tmp_path, content, message):
    """A stale id that passes the prefix check is pytest's to reject: it errors the
    lane instead of passing having run nothing."""
    suite = Path(runner.ROOT) / "tests/integration"
    ids = tmp_path / "ids.txt"
    ids.write_text(content)
    with pytest.raises(RuntimeError, match=message):
        runner.selected_test_ids(ids, suite)


def test_tests_file_conflicts_with_filters_and_shards(capsys):
    # The filters parser is rebuilt inside arguments(); exercise the conflict rules
    # through the public entrypoint with a stub that captures the parse error.
    with pytest.raises(SystemExit):
        runner.arguments(
            [
                "--python", "3.12", "--ug-version", "checkout", "--claude-version", "2.1.290",
                "--tests-file", "ids.txt", "--", "-m", "live",
            ]
        )  # fmt: skip
    assert "Pass --tests-file alone" in capsys.readouterr().err


def test_tests_file_runs_report_the_first_outcome_without_reruns():
    # The suite ini's `--reruns 1` would count a fail-then-pass as recovered.
    args = runner.arguments(
        [
            "--python", "3.12", "--ug-version", "checkout", "--claude-version", "2.1.290",
            "--installation-only", "--tests-file", "ids.txt",
        ]
    )  # fmt: skip
    assert args.pytest_args[-2:] == ["--reruns", "0"]
