"""Real-transport coverage for Cowork validation budget ownership."""

import pytest

from ucode import config_io
from ucode.agents.desktop import cowork_routing
from ucode.smart_routing import route_validation


@pytest.mark.real_validation_transport
@pytest.mark.parametrize(
    "timeout",
    [
        None,
        route_validation.VALIDATION_TIMEOUT_SECONDS,
        route_validation.VALIDATION_TIMEOUT_SECONDS + 0.001,
    ],
    ids=["session-control", "equal-budget", "rounded-above-budget"],
)
def test_validation_timeout_only_disables_a_session_owned_check(stallable_router, timeout):
    requests, url, stalls = stallable_router
    # The pace is per body byte: the ~22-byte reply trickles for ~13 s, past the real
    # VALIDATION_TIMEOUT_SECONDS, without any single read idling long enough to time out.
    # Only a timed-out check returns None below; a completed one would return True.
    stalls["validations"] = [0.6]
    config = {
        "workspace": url,
        "models": ["system.ai.claude-sonnet-4-6"],
        "headers": {},
        "router_name": "test",
    }
    payload = {
        "hook_event_name": "NativeControl" if timeout is None else "NativeRoute",
        "session_id": "validation-deadline",
    }

    result = cowork_routing._validated(config, payload, "test-token", config, timeout)

    verdict_path = cowork_routing._validation_path(config, payload)
    controls_path = cowork_routing._controls_path(config, payload)
    assert len(requests) == 1
    if timeout is None:
        assert result is False
        assert (
            config_io.read_json_safe(verdict_path)["validation_failure_reason"]
            == route_validation.TIMED_OUT_FAILURE_REASON
        )
        assert config_io.read_json_safe(controls_path) == {
            cowork_routing.ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0"
        }
    else:
        assert result is None
        assert not verdict_path.exists()
        assert not controls_path.exists()
        assert cowork_routing._validated(config, payload, "test-token", config, timeout) is True
        assert config_io.read_json_safe(verdict_path)["routing_disabled"] is False
        assert not controls_path.exists()
