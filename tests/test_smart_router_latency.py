"""Deterministic timing probes for prompt holds and per-spawn router requests."""

import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ucode.smart_routing import routing, v2


@pytest.mark.parametrize(
    "selector,delay,failed,deadline",
    [
        ("generic", 8.0, False, 30.0),
        ("generic", 30.0, True, 30.0),
        ("claude", 8.0, False, 20.0),
        ("claude", 20.0, True, 20.0),
    ],
)
def test_route_selection_has_one_attempt_with_the_harness_deadline(
    monkeypatch, selector, delay, failed, deadline
):
    """The transport delay is paid once, with no SDK retry/backoff multiplier."""
    elapsed = 0.0

    def request(request, *, timeout):
        nonlocal elapsed
        assert timeout == deadline
        elapsed += delay
        if failed:
            raise TimeoutError("controlled router timeout")
        offered = json.loads(request.data)["route_options"][0]
        return io.BytesIO(json.dumps({"route_selection": [{"route_option": offered}]}).encode())

    transport = Mock(side_effect=request)
    monkeypatch.setattr(routing.urllib.request, "urlopen", transport)
    monkeypatch.setattr(routing, "time", SimpleNamespace(perf_counter=lambda: elapsed))
    if selector == "claude":
        decision, reason = v2.request_claude_routing_decision(
            "https://router.invalid", "synthetic-token", "inspect parser", ["claude-sonnet-4-6"]
        )
    else:
        decision, reason = routing.select_route(
            "https://router.invalid",
            "synthetic-token",
            "inspect parser",
            [("candidate", None)],
            router_name="test",
        )
    assert transport.call_count == 1
    assert elapsed == delay
    assert (decision is None) is failed
    assert (reason is not None) is failed
    print(
        f"{selector}: router_failed={failed}, added_wait_seconds={elapsed:.2f}, attempts={transport.call_count}"
    )
