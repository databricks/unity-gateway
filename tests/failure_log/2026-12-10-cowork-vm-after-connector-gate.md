- date: 2026-12-10
- test: `tests/test_macos_cowork_harness.py::test_mcp_task_waits_for_vm_and_connector_before_preparing_or_opening_task`
- kind: caught regression
- PR: #2273

The VM could fail while the MCP connector readiness wait was in progress, after the earlier
startup check had passed. Recheck the current VM and Desktop process after connector readiness
with no additional startup wait budget and before creating or opening the functional MCP task.
