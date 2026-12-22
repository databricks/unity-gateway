- date: 2026-12-21
- test: `tests/test_codex_managed_routing.py::test_managed_wait_cap_without_readable_controls`
- kind: caught regression
- PR: #2611

Deleting the controls file left a managed subagent wait at one hour. The managed hook now applies the existing ten-minute cap after verifying the launch and before reading session controls.
