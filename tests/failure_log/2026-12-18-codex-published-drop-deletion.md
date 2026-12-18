- date: 2026-12-18
- test: `tests/test_configure_preserve_sessions.py::TestPublishedGlobalPreserveSessions::test_keeps_dropped_agent_paths_in_marker`
- kind: caught regression
- PR: https://github.com/databricks/unity-gateway/pull/2495

Hook-policy composition converted a planned deletion to an empty TOML replacement.
That stopped preserve-sessions from retaining the dropped agent's recorded path.
Keep deletion when no hook policy remains; retain external hook policy as before.
The focused composer regression distinguishes deletion from an explicit empty write.
