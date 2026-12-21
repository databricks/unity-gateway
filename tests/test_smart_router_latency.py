"""Router requests use the caller's remaining deadline without extra attempts."""

import io
import json
import time
from unittest.mock import Mock

import pytest

from ucode.smart_routing import attachment_context, routing, v2


@pytest.mark.parametrize("mode", ["generic", "off", "on", "floor"])
@pytest.mark.parametrize("failed", [False, True])
def test_route_deadline_and_single_attempt(monkeypatch, mode, failed):
    workspace, token, prompt = "https://router.invalid", "synthetic-token", "inspect parser"

    def request(request, *, timeout):
        if mode == "generic":
            assert timeout == routing.REQUEST_TIMEOUT_S
        elif mode == "floor":
            assert timeout == 1.0
        elif mode == "off":
            # A declined gate still charges its checks to the request timeout.
            assert v2.CLAUDE_ROUTE_SELECTION_TIMEOUT_S - 0.5 < timeout
            assert timeout <= v2.CLAUDE_ROUTE_SELECTION_TIMEOUT_S
        else:
            assert 0 < timeout < v2.CLAUDE_ROUTE_SELECTION_TIMEOUT_S
        body = json.loads(request.data)
        if mode != "generic":
            config = body["route_selector"].get("config", {}).get("smart_router", {})
            assert config.get("attachment_context") == (None if mode == "off" else {"items": []})
        if failed:
            raise TimeoutError("controlled router timeout")
        offered = body["route_options"][0]
        return io.BytesIO(json.dumps({"route_selection": [{"route_option": offered}]}).encode())

    transport = Mock(side_effect=request)
    monkeypatch.setattr(routing.urllib.request, "urlopen", transport)
    if mode != "generic":
        if mode == "floor":
            monkeypatch.setattr(v2, "CLAUDE_ROUTE_SELECTION_TIMEOUT_S", 1.01)

        def resolve(*_args, **_kwargs):
            time.sleep(0.05)
            return {"items": []}

        monkeypatch.setattr(attachment_context, "_resolver_enabled", lambda *_a: mode != "off")
        monkeypatch.setattr(attachment_context, "_is_file", lambda _path: True)
        monkeypatch.setattr(attachment_context, "_routing_payload", resolve)
        args = ({"workspace": workspace}, token, prompt, ["claude-sonnet-4-6"])
        if failed:
            with pytest.raises(RuntimeError, match="router request failed"):
                v2._route_claude_prompt(*args, session_id="session")
        else:
            assert v2._route_claude_prompt(*args, session_id="session").model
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
