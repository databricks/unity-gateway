"""Unit tests for bench/terminal_bench/bench_auth.py."""

from __future__ import annotations

import importlib.util
import json
from io import BytesIO
from pathlib import Path

import pytest

from tests.owners import TestOwner

ROOT = Path(__file__).parent.parent
BENCH_AUTH_PATH = ROOT / "bench" / "terminal_bench" / "bench_auth.py"
SPEC = importlib.util.spec_from_file_location("terminal_bench_auth", BENCH_AUTH_PATH)
assert SPEC is not None and SPEC.loader is not None
bench_auth = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench_auth)


@pytest.mark.owner(test_owner=TestOwner.MAX_ROZEN_OSS_DB)
def test_minted_oauth_token_is_masked_in_github_actions(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("UG_BENCH_CLIENT_ID", "client-id")
    monkeypatch.setenv("UG_BENCH_CLIENT_SECRET", "client-secret")

    def fake_urlopen(request, timeout):
        return BytesIO(json.dumps({"access_token": "minted-jwt-token"}).encode())

    monkeypatch.setattr(bench_auth.urllib.request, "urlopen", fake_urlopen)

    token = bench_auth.bearer("https://example.databricks.com")

    assert token == "minted-jwt-token"
    assert capsys.readouterr().out == "::add-mask::minted-jwt-token\n"


@pytest.mark.owner(test_owner=TestOwner.MAX_ROZEN_OSS_DB)
def test_minted_oauth_token_does_not_emit_mask_outside_github_actions(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("UG_BENCH_CLIENT_ID", "client-id")
    monkeypatch.setenv("UG_BENCH_CLIENT_SECRET", "client-secret")

    def fake_urlopen(request, timeout):
        return BytesIO(json.dumps({"access_token": "minted-jwt-token"}).encode())

    monkeypatch.setattr(bench_auth.urllib.request, "urlopen", fake_urlopen)

    token = bench_auth.bearer("https://example.databricks.com")

    assert token == "minted-jwt-token"
    assert capsys.readouterr().out == ""


@pytest.mark.owner(test_owner=TestOwner.MAX_ROZEN_OSS_DB)
def test_prefetched_bearer_is_masked_in_github_actions(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("UG_BENCH_CLIENT_ID", raising=False)
    monkeypatch.delenv("UG_BENCH_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("DATABRICKS_BEARER", "prefetched-token")

    token = bench_auth.bearer("https://example.databricks.com")

    assert token == "prefetched-token"
    assert capsys.readouterr().out == "::add-mask::prefetched-token\n"


@pytest.mark.owner(test_owner=TestOwner.MAX_ROZEN_OSS_DB)
@pytest.mark.parametrize("bad_token", ["", "token\n::error::injected", "token with spaces", None])
def test_invalid_oauth_token_rejected_before_masking(monkeypatch, capsys, bad_token):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("UG_BENCH_CLIENT_ID", "client-id")
    monkeypatch.setenv("UG_BENCH_CLIENT_SECRET", "client-secret")

    def fake_urlopen(request, timeout):
        return BytesIO(json.dumps({"access_token": bad_token}).encode())

    monkeypatch.setattr(bench_auth.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(RuntimeError, match="no valid access_token"):
        bench_auth.bearer("https://example.databricks.com")
    assert capsys.readouterr().out == ""


@pytest.mark.owner(test_owner=TestOwner.MAX_ROZEN_OSS_DB)
def test_agent_env_strips_sp_secrets_and_masks_minted_token(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("UG_BENCH_CLIENT_ID", "client-id")
    monkeypatch.setenv("UG_BENCH_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("UG_BENCH_SP_WORKSPACE", "https://bench.databricks.com")

    def fake_urlopen(request, timeout):
        return BytesIO(json.dumps({"access_token": "task-jwt"}).encode())

    monkeypatch.setattr(bench_auth.urllib.request, "urlopen", fake_urlopen)

    env = bench_auth.agent_env(
        {
            "UG_BENCH_CLIENT_ID": "client-id",
            "UG_BENCH_CLIENT_SECRET": "client-secret",
            "PATH": "/usr/bin",
        }
    )

    assert "UG_BENCH_CLIENT_ID" not in env
    assert "UG_BENCH_CLIENT_SECRET" not in env
    assert env["DATABRICKS_HOST"] == "https://bench.databricks.com"
    assert env["DATABRICKS_BEARER"] == "task-jwt"
    assert env["PATH"] == "/usr/bin"
    assert capsys.readouterr().out == "::add-mask::task-jwt\n"
