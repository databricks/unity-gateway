"""Installed-product customer journey for Claude Code OpenTelemetry export."""

import os
import time
from contextlib import suppress

import pytest
from utils.constants import CLAUDE_TEST_MODEL
from utils.evidence import FileTask, claude_telemetry_debug_summary, fresh_id
from utils.managed import use_managed_config_fixture
from utils.sql import resolve_trace_table, resolve_warehouse_id, wait_for_count

from tests.owners import TestOwner

pytestmark = [pytest.mark.live, pytest.mark.claude]


@pytest.mark.owner(test_owner=TestOwner.TT_LE)
def test_ug_claude_exports_trace_to_configured_table(live_session, workspace):
    """Scenario: resolve the trace table, configure Claude, and run a uniquely marked task.

    Expected: the real agent task completes and, after the ingestion window, the
    configured trace table contains a Claude span carrying the same marker.
    """
    session = live_session
    bearer = session.env["DATABRICKS_BEARER"]
    table = resolve_trace_table(workspace, bearer)
    warehouse_id = os.environ.get("UG_INTEGRATION_WAREHOUSE_ID", "").strip()
    warehouse_id = warehouse_id or resolve_warehouse_id(workspace, bearer)
    marker = f"ug-claude-trace-{fresh_id()}"
    task = FileTask(session)
    use_managed_config_fixture(session, "claude_tracing")
    session.run(
        "configure",
        "--workspace",
        workspace,
        "--skip-validate",
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
    )
    session.env["OTEL_RESOURCE_ATTRIBUTES"] = f"ug_integration_marker={marker}"
    debug_file = session.home / "claude-trace-debug.log"
    try:
        result = session.run(
            "claude",
            "--",
            "-p",
            f"{task.prompt} Trace correlation marker: {marker}",
            "--output-format",
            "json",
            "--allowedTools",
            "Read",
            "--model",
            CLAUDE_TEST_MODEL,
            "--debug-file",
            str(debug_file),
            timeout=180,
        )
    finally:
        with suppress(OSError):
            session.record(
                "claude-telemetry-debug.json", claude_telemetry_debug_summary(debug_file)
            )
        with suppress(OSError):
            debug_file.unlink(missing_ok=True)
    task.assert_headless_answer("claude", result)

    time.sleep(30)
    marker_query = (
        f"SELECT COUNT(*) FROM {table} "
        "WHERE time > current_timestamp() - INTERVAL 10 MINUTES "
        "AND variant_get(resource.attributes, '$[\"ug_integration_marker\"]', 'STRING') = :marker"
    )
    count = wait_for_count(
        workspace,
        bearer,
        warehouse_id,
        marker_query,
        [{"name": "marker", "value": marker, "type": "STRING"}],
    )
    model_count = wait_for_count(
        workspace,
        bearer,
        warehouse_id,
        marker_query
        + " AND variant_get(attributes, '$[\"gen_ai.request.model\"]', 'STRING') = :model",
        [
            {"name": "marker", "value": marker, "type": "STRING"},
            {"name": "model", "value": CLAUDE_TEST_MODEL, "type": "STRING"},
        ],
    )
    session.record(
        "trace-query.json",
        {"marker": marker, "table": table, "count": count, "model_count": model_count},
    )
    assert count > 0
    assert model_count > 0, f"Claude span for {marker} lacked model={CLAUDE_TEST_MODEL}"
