- date: 2026-12-15
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_smart_router_session_toggles`
- kind: pending investigation
- PR: #2416

The native on command timed out in one run; a retry encountered an approval dialog whose accessibility text did not expose the expected command. Capture the full tree and native rollout before deciding whether the approval applies to the intended command.
