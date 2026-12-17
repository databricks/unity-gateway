- date: 2026-12-10
- test: `tests/test_macos_cowork_harness.py::test_mcp_task_waits_for_vm_and_connector_before_preparing_or_opening_task`
- kind: caught regression
- PR: #2273

The MCP path opened and prepared its functional task before the connector wait, and a
shared Desktop skipped the VM readiness gate before opening that task. Keep the warm-up
separate, require current-launch VM and connector readiness, then prepare and open the
functional MCP task. Connector failure leaves that task uncreated.
