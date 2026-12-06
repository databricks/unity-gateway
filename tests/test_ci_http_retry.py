"""Component checks for the shared CI DNS-retry helper."""

import socket
import urllib.error

import pytest

from scripts import ci_http_retry
from tests.owners import TestOwner


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize("errno_name", ["EAI_NONAME", "EAI_AGAIN"])
def test_retry_recovers_after_resolver_outage_with_bounded_backoff(monkeypatch, errno_name):
    calls, waits = [], []
    monkeypatch.setattr(ci_http_retry.time, "sleep", waits.append)

    def request():
        calls.append(1)
        if len(calls) < 3:
            raise urllib.error.URLError(
                socket.gaierror(getattr(socket, errno_name), "lookup failed")
            )
        return "minted"

    assert ci_http_retry.retry_on_dns_failure(request) == "minted"
    assert len(calls) == 3
    assert waits == [2, 4]


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_retry_exhausts_after_three_resolver_outages(monkeypatch):
    calls = []
    monkeypatch.setattr(ci_http_retry.time, "sleep", lambda seconds: None)
    failure = urllib.error.URLError(socket.gaierror(socket.EAI_AGAIN, "lookup failed"))

    def request():
        calls.append(1)
        raise failure

    with pytest.raises(urllib.error.URLError) as raised:
        ci_http_retry.retry_on_dns_failure(request)
    assert raised.value is failure
    assert len(calls) == 3


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize(
    "failure",
    [
        urllib.error.HTTPError("https://workspace.example", 503, "failed", {}, None),
        urllib.error.URLError(TimeoutError("timed out")),
        # A permanent resolver misconfiguration stays fatal, as in is_transient_transport.
        urllib.error.URLError(socket.gaierror(socket.EAI_FAIL, "lookup failed")),
    ],
)
def test_non_dns_failures_are_not_retried(failure):
    calls = []

    def request():
        calls.append(1)
        raise failure

    with pytest.raises(urllib.error.URLError):
        ci_http_retry.retry_on_dns_failure(request)
    assert len(calls) == 1
