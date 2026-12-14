"""The registered effort flag controls supported routed decisions."""

import io
import json

import pytest

from ucode.smart_routing import codex_routing, routing


@pytest.mark.parametrize(
    ("harness", "enabled", "expected"),
    [("codex", "0", None), ("codex", "1", "high"), ("claude", "1", None)],
)
def test_routing_effort_follows_registered_flag(monkeypatch, harness, enabled, expected):
    monkeypatch.setenv("ENABLE_SMART_ROUTING_EFFORT", enabled)

    def respond(request, timeout):
        option = json.loads(request.data)["route_options"][0]
        body = {
            "route_selection": [{"route_option": option, "params": {"reasoning_effort": "high"}}]
        }
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(routing.urllib.request, "urlopen", respond)
    if harness == "codex":
        decision, error = codex_routing.request_routing_decision(
            "https://example.com", "token", "task", ["model-a"]
        )
    else:
        decision, error = routing.select_route(
            "https://example.com", "token", "task", [("model-a", harness)], router_name="stable"
        )
    assert error is None
    assert decision.reasoning_effort == expected


@pytest.mark.parametrize(
    ("inherited", "override", "expected"), [("1", "0", None), ("0", "1", "high")]
)
def test_codex_effort_uses_session_override(monkeypatch, tmp_path, inherited, override, expected):
    monkeypatch.setenv("ENABLE_SMART_ROUTING_EFFORT", inherited)
    controls = tmp_path / "env.json"
    controls.write_text(json.dumps({"ENABLE_SMART_ROUTING_EFFORT": override}))
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))

    def respond(request, timeout):
        option = json.loads(request.data)["route_options"][0]
        return io.BytesIO(
            json.dumps(
                {
                    "route_selection": [
                        {"route_option": option, "params": {"reasoning_effort": "high"}}
                    ]
                }
            ).encode()
        )

    monkeypatch.setattr(routing.urllib.request, "urlopen", respond)
    decision, error = codex_routing.request_routing_decision(
        "https://example.com", "token", "task", ["system.ai.glm-5-2"]
    )
    assert error is None
    assert decision.reasoning_effort == expected
