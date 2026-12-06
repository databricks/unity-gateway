"""Exercise Claude launch failure diagnostics without a live provider."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests import test_e2e
from tests.owners import TestOwner
from ucode.agents import claude
from ucode.constants import AI_GATEWAY_REQUEST_TAGS_ENV_VAR, AI_GATEWAY_REQUEST_TAGS_HEADER


def _prepare_launch(monkeypatch, code):
    monkeypatch.setattr(test_e2e, "_require_binary", lambda _name: None)

    # Avoid live managed-config discovery while exercising the real header renderer.
    def write_config(state, model):
        overlay, _ = claude.render_overlay(state["workspace"], model)
        claude.CLAUDE_SETTINGS_PATH.write_text(json.dumps(overlay), encoding="utf-8")

    monkeypatch.setattr(claude, "write_tool_config", write_config)
    monkeypatch.setattr(claude, "validate_cmd", lambda _binary: [sys.executable, "-c", code])


def _invoke_launch(tmp_path, monkeypatch, token):
    test_e2e.TestClaudeLaunch().test_launch_claude_per_model(
        ("opus", "system.ai.claude-opus-5-5"),
        tmp_path,
        monkeypatch,
        {},
        "https://example.invalid",
        token,
    )


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
@pytest.mark.parametrize(
    ("inherited", "expected"),
    [
        (None, {}),
        ('{"source":"ci","ug_ci_case":"stale"}', {"source": "ci"}),
        ("not-json", {}),
        ('["not-an-object"]', {}),
        ('{\n"source":"ci"}', {}),
    ],
)
def test_launch_request_tags_preserve_valid_inherited_tags(
    tmp_path, monkeypatch, inherited, expected
):
    if inherited is None:
        monkeypatch.delenv(AI_GATEWAY_REQUEST_TAGS_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(AI_GATEWAY_REQUEST_TAGS_ENV_VAR, inherited)
    _prepare_launch(monkeypatch, "print('hello')")
    _invoke_launch(tmp_path, monkeypatch, "synthetic-token")

    settings = json.loads((tmp_path / "claude_config" / "settings.json").read_text())
    headers = settings["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
    prefix = f"{AI_GATEWAY_REQUEST_TAGS_HEADER}: "
    tags = json.loads(
        next(header[len(prefix) :] for header in headers if header.startswith(prefix))
    )
    assert re.fullmatch(r"[0-9a-f]{24}", tags.pop("ug_ci_case"))
    assert tags == expected


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_refusal_is_failure_with_correlated_redacted_native_diagnostics(tmp_path, monkeypatch):
    monkeypatch.delenv(AI_GATEWAY_REQUEST_TAGS_ENV_VAR, raising=False)
    token = 'synthetic"secret\\token'
    monkeypatch.setenv("CUSTOM_CLIENT_SECRET", "other-sensitive-value")
    _prepare_launch(
        monkeypatch,
        "import os,sys; "
        "print('provider trace ' + 'x'*350); "
        "print('API Error: safeguards flagged this message; safe, normal conversations ' "
        "+ os.environ['ANTHROPIC_API_KEY'] + ' ' + os.environ['CUSTOM_CLIENT_SECRET'], file=sys.stderr); "
        "sys.exit(1)",
    )
    with pytest.raises(pytest.fail.Exception) as error:
        _invoke_launch(tmp_path, monkeypatch, token)
    message = str(error.value)
    case_id = re.search(r"ug_ci_case=([0-9a-f]{24})", message).group(1)
    settings = json.loads((tmp_path / "claude_config" / "settings.json").read_text())
    headers = settings["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
    assert f'{AI_GATEWAY_REQUEST_TAGS_HEADER}: {{"ug_ci_case": "{case_id}"}}' in headers
    assert "rc=1" in message and "safeguards flagged this message" in message
    assert "safe, normal conversations" in message and "provider trace" in message
    assert token not in message and "other-sensitive-value" not in message
    assert "<redacted>" in message


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_successful_launch_still_requires_nonempty_output(tmp_path, monkeypatch):
    _prepare_launch(monkeypatch, "print('hello')")
    _invoke_launch(tmp_path, monkeypatch, "synthetic-token")


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_empty_output_is_still_a_failure(tmp_path, monkeypatch):
    _prepare_launch(monkeypatch, "pass")
    with pytest.raises(pytest.fail.Exception) as error:
        _invoke_launch(tmp_path, monkeypatch, "synthetic-token")
    assert "rc=0" in str(error.value) and "ug_ci_case=" in str(error.value)


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_forced_refusal_appears_redacted_in_pytest_log(tmp_path):
    script = tmp_path / "test_refusal.py"
    script.write_text(
        """from tests.test_claude_launch_diagnostics import _invoke_launch, _prepare_launch

def test_refusal(tmp_path, monkeypatch):
    _prepare_launch(monkeypatch, "import os,sys; print('API Error: safeguards flagged this message ' + os.environ['ANTHROPIC_API_KEY'], file=sys.stderr); sys.exit(1)")
    _invoke_launch(tmp_path, monkeypatch, 'simulated-credential')
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", os.devnull, str(script), "-q"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=30,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1
    assert "API Error: safeguards flagged this message" in output
    assert re.search(r"ug_ci_case=[0-9a-f]{24}", output)
    assert "<redacted>" in output and "simulated-credential" not in output


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_timeout_keeps_partial_streams_and_retry_marker(tmp_path, monkeypatch):
    _prepare_launch(monkeypatch, "print('unused')")

    # A synthetic timeout avoids waiting for the real 90-second process deadline.
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(
            args[0], 90, output=b"partial synthetic-token", stderr=b"error synthetic-token"
        )

    monkeypatch.setattr(test_e2e, "_run_agent", timeout)
    with pytest.raises(pytest.fail.Exception) as error:
        _invoke_launch(tmp_path, monkeypatch, "synthetic-token")
    message = str(error.value)
    assert "TimeoutExpired" in message and "ug_ci_case=" in message
    assert "partial <redacted>" in message and "error <redacted>" in message
    assert "synthetic-token" not in message
