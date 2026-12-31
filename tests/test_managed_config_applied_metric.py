"""``managed_config_applied``: one count per agent launch that applies a stored managed config."""

from __future__ import annotations

import requests
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest

from ucode import metrics
from ucode.metrics import exporter

HOST = "https://dbc-test.cloud.databricks.com"


def test_registered_as_a_counter():
    assert metrics.MANAGED_CONFIG_APPLIED == "managed_config_applied"
    assert metrics.MANAGED_CONFIG_APPLIED in metrics.COUNTER_METRICS
    for label in ("agent", "command", "config_scope"):
        assert label in metrics.STRING_LABELS
    assert "cache_hit" in metrics.BOOL_LABELS


def test_records_one_with_its_labels(metrics_recorder):
    metrics.set_context(agent="claude")
    metrics.record_managed_config_applied(agent="claude", config_scope="machine", cache_hit=True)
    applied = [p for p in metrics_recorder.pending if p[1] == metrics.MANAGED_CONFIG_APPLIED]
    assert len(applied) == 1
    _workspace, _name, value, labels = applied[0]
    assert value == 1
    assert labels["agent"] == "claude"
    assert labels["command"] == "claude"
    assert labels["config_scope"] == "machine"
    assert labels["cache_hit"] is True


def test_exporter_batch_carries_name_and_labels(monkeypatch):
    sent = []

    def send(_session, prepared, **kwargs):
        sent.append(prepared)
        response = requests.Response()
        response.status_code = 200
        response._content = b""
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    exporter.export_batch(
        {
            "workspace": HOST,
            "token": "fake-token",
            "headers": {},
            "observations": [
                (
                    metrics.MANAGED_CONFIG_APPLIED,
                    1,
                    {
                        "agent": "codex",
                        "command": "codex",
                        "config_scope": "user",
                        "cache_hit": True,
                        "sha": "abcdef012345",  # not a label: must not ship
                    },
                )
            ],
        }
    )
    assert len(sent) == 1
    request = ExportMetricsServiceRequest.FromString(sent[0].body)
    metric = request.resource_metrics[0].scope_metrics[0].metrics[0]
    assert metric.name == "managed_config_applied"
    point = metric.sum.data_points[0]
    assert point.as_int == 1 or point.as_double == 1
    attrs = {a.key: a.value for a in point.attributes}
    assert set(attrs) == {"agent", "command", "config_scope", "cache_hit"}
    assert attrs["agent"].string_value == "codex"
    assert attrs["config_scope"].string_value == "user"
    assert attrs["cache_hit"].bool_value is True


def _applied(recorder) -> list[dict]:
    return [p[3] for p in recorder.pending if p[1] == metrics.MANAGED_CONFIG_APPLIED]


def test_launch_records_the_cache_state_it_is_given(metrics_recorder, monkeypatch):
    from ucode import cli
    from ucode import managed_config as mc_mod

    # The global is the opposite of each launch's own read: the label follows the argument.
    monkeypatch.setattr(mc_mod, "_last_read_cache_hit", False)
    cli._record_managed_config_applied("claude", cache_hit=True)
    monkeypatch.setattr(mc_mod, "_last_read_cache_hit", True)
    cli._record_managed_config_applied("codex", cache_hit=False)
    applied = _applied(metrics_recorder)
    assert [(a["agent"], a["cache_hit"]) for a in applied] == [("claude", True), ("codex", False)]
    assert all("config_scope" in a for a in applied)


def test_saved_read_is_a_cache_hit_with_no_config_call(monkeypatch):
    from ucode import managed_config as mc_mod

    manifest = mc_mod.ManagedConfigResult({"update_time": "2026-09-11T16:09:31Z"}, False)

    def refuse(*_args, **_kwargs):
        raise AssertionError("coding-agent-configs read on a configured launch")

    for name in ("get_managed_config", "fetch_managed_coding_agent_configs"):
        monkeypatch.setattr(mc_mod, name, refuse)
    monkeypatch.setattr(mc_mod, "managed_launch_workspace", lambda ws: ws)
    monkeypatch.setattr(mc_mod, "_managed_policy_source", lambda ws: "machine")
    monkeypatch.setattr(mc_mod.config_io, "is_dry_run", lambda: False)
    monkeypatch.setattr(mc_mod, "_saved_result", lambda ws, **_: manifest)
    monkeypatch.setattr(mc_mod, "_last_read_cache_hit", False)
    assert mc_mod.refresh_managed_config({"workspace": HOST}) == manifest
    assert mc_mod.last_read_cache_hit() is True


def test_fresh_read_is_not_a_cache_hit(monkeypatch):
    from ucode import managed_config as mc_mod

    monkeypatch.setattr(mc_mod, "_last_read_cache_hit", True)
    monkeypatch.setattr(mc_mod, "managed_launch_workspace", lambda ws: None)
    mc_mod.refresh_managed_config({"workspace": HOST})
    assert mc_mod.last_read_cache_hit() is False
