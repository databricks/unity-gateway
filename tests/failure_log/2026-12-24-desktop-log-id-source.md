- date: 2026-12-24
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_session_commands`
- kind: test bug
- PR: #2683

The first native attempt routed its child successfully, then requested logs detail
with an ID from the routing audit. Audit records and session-history records have
independent IDs, so the native reader correctly returned decision not found.
Select the latest ID from the actual native logs table, as the skill instructs.
Keep the routing correlation and exact native report assertions unchanged.
