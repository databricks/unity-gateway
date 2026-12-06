"""Check Gemini auth-recovery correlation without a live gateway."""

import io
import json
import re
from types import SimpleNamespace
from urllib import error as urllib_error

import pytest

from tests import test_e2e
from tests.owners import TestOwner
from ucode.constants import AI_GATEWAY_REQUEST_TAGS_ENV_VAR, AI_GATEWAY_REQUEST_TAGS_HEADER


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
@pytest.mark.parametrize(
    ("inherited", "expected"),
    [
        (None, {}),
        ('{"source":"ci","ug_ci_case":"stale"}', {"source": "ci"}),
        ("not-json", {}),
    ],
)
def test_auth_recovery_gets_fresh_correlated_request_tags(monkeypatch, capsys, inherited, expected):
    if inherited is None:
        monkeypatch.delenv(AI_GATEWAY_REQUEST_TAGS_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(AI_GATEWAY_REQUEST_TAGS_ENV_VAR, inherited)
    request = SimpleNamespace(
        node=SimpleNamespace(
            originalname="test_recovers_when_initial_token_empty",
            cls=test_e2e.TestGeminiAuthRecovery,
        )
    )
    first = test_e2e._launch_case_tag.__wrapped__(request, monkeypatch)
    case_id = test_e2e._launch_case_tag.__wrapped__(request, monkeypatch)
    assert re.fullmatch(r"[0-9a-f]{24}", case_id)
    assert case_id != first
    assert f"ug_ci_case={case_id}" in capsys.readouterr().out

    # Replace only the HTTP transport: inspect the real smoke request on the wire boundary.
    def respond(req, timeout):
        tags = json.loads(req.get_header(AI_GATEWAY_REQUEST_TAGS_HEADER.capitalize()))
        assert tags.pop("ug_ci_case") == case_id
        assert tags == expected
        assert req.get_header("Authorization") == "Bearer synthetic-credential"
        assert timeout == 30
        return io.BytesIO(b'{"candidates":[{"content":{"parts":[{"text":"hello"}]}}]}')

    monkeypatch.setattr(test_e2e.urllib_request, "urlopen", respond)
    assert (
        test_e2e._run_gemini_gateway_smoke(
            "https://example.invalid", "system.ai.gemini-4-argon", "synthetic-credential"
        )
        == "hello"
    )


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
@pytest.mark.parametrize("failure", ["timeout", "url-timeout", "http"])
def test_auth_recovery_failure_identifies_the_sent_case(monkeypatch, failure):
    case_id = "0123456789abcdef01234567"
    monkeypatch.setenv(AI_GATEWAY_REQUEST_TAGS_ENV_VAR, json.dumps({"ug_ci_case": case_id}))

    # Force transport errors without waiting for a provider or the real socket deadline.
    def fail(req, timeout):
        tags = json.loads(req.get_header(AI_GATEWAY_REQUEST_TAGS_HEADER.capitalize()))
        assert tags["ug_ci_case"] == case_id
        if failure == "http":
            raise urllib_error.HTTPError(
                req.full_url, 503, "Unavailable", None, io.BytesIO(b"upstream unavailable")
            )
        error = TimeoutError("read timed out")
        if failure == "url-timeout":
            raise urllib_error.URLError(error)
        raise error

    monkeypatch.setattr(test_e2e.urllib_request, "urlopen", fail)
    with pytest.raises(AssertionError) as exc:
        test_e2e._run_gemini_gateway_smoke(
            "https://example.invalid", "system.ai.gemini-4-argon", "synthetic-credential"
        )
    message = str(exc.value)
    assert f"ug_ci_case={case_id}" in message
    assert "model=system.ai.gemini-4-argon" in message
    assert "synthetic-credential" not in message
    if failure == "http":
        assert "HTTP 503" in message and "upstream unavailable" in message
    else:
        assert re.search(r"timed out after [0-9]+s", message)


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_auth_recovery_without_tags_does_not_invent_correlation(monkeypatch):
    monkeypatch.delenv(AI_GATEWAY_REQUEST_TAGS_ENV_VAR, raising=False)

    def fail(req, timeout):
        assert req.get_header(AI_GATEWAY_REQUEST_TAGS_HEADER.capitalize()) is None
        raise TimeoutError("read timed out")

    monkeypatch.setattr(test_e2e.urllib_request, "urlopen", fail)
    with pytest.raises(AssertionError, match="ug_ci_case=unavailable"):
        test_e2e._run_gemini_gateway_smoke(
            "https://example.invalid", "system.ai.gemini-4-argon", "synthetic-credential"
        )
