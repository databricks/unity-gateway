"""Router requests use the caller's remaining deadline without extra attempts."""

import io
import json
import time
from unittest.mock import Mock

import pytest

from ucode.smart_routing import attachment_context, routing, v2


@pytest.mark.parametrize("selector", ["generic", "claude"])
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("clamped", [False, True])
def test_route_deadline_and_single_attempt(monkeypatch, selector, failed, clamped):
    def request(request, *, timeout):
        if selector == "claude":
            assert timeout == 1.0 if clamped else 0 < timeout < v2.CLAUDE_ROUTE_SELECTION_TIMEOUT_S
        else:
            assert timeout == routing.REQUEST_TIMEOUT_S
        if failed:
            raise TimeoutError("controlled router timeout")
        offered = json.loads(request.data)["route_options"][0]
        return io.BytesIO(json.dumps({"route_selection": [{"route_option": offered}]}).encode())

    transport = Mock(side_effect=request)
    monkeypatch.setattr(routing.urllib.request, "urlopen", transport)
    if selector == "claude":
        if clamped:
            monkeypatch.setattr(v2, "CLAUDE_ROUTE_SELECTION_TIMEOUT_S", 1.01)

        def resolve(*_args, **_kwargs):
            time.sleep(0.05)
            return {"items": []}

        resolver = Mock(side_effect=resolve)
        monkeypatch.setattr(attachment_context, "enabled", lambda _agent: True)
        monkeypatch.setattr(attachment_context, "_is_file", lambda _path: True)
        monkeypatch.setattr(attachment_context, "routing_payload", resolver)
        args = (
            {"workspace": "https://router.invalid"},
            "synthetic-token",
            "inspect parser",
            ["claude-sonnet-4-6"],
        )
        if failed:
            with pytest.raises(RuntimeError, match="router request failed"):
                v2._route_claude_prompt(*args, session_id="session")
        else:
            assert v2._route_claude_prompt(*args, session_id="session").model
        resolver.assert_called_once_with("inspect parser", "session", None, agent="claude")
    else:
        decision, reason = routing.select_route(
            "https://router.invalid",
            "synthetic-token",
            "inspect parser",
            [("candidate", None)],
            router_name="test",
        )
        assert (decision is None) is failed
        assert (reason is not None) is failed
    assert transport.call_count == 1
