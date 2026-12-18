"""The session log records a routed decision without claiming it was applied."""

import pytest

from ucode.smart_routing import routing, session_log


@pytest.mark.parametrize("effort", [None, "high"])
def test_decision_log_only_records_a_proposed_effort(tmp_path, monkeypatch, effort):
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path)
    decision = routing.RoutingDecision(
        "selected", "reason", (("selected", "codex"),), "stable", reasoning_effort=effort
    )
    session_log.append_decision(
        "codex", {"session_id": "s1"}, "task", decision, "requested", routing_ms=10
    )
    (record,) = session_log.read_decisions("codex", "s1")
    assert record.get("effort") == effort
    detail = session_log.render_detail(record)
    assert ("Selected effort:" in detail) is (effort is not None)
