- date: 2026-12-24
- test: `tests/test_codex_desktop_controls_recovery.py::test_capability_probe_timeout_is_an_actionable_cli_error`
- kind: caught regression
- PR: [#2683](https://github.com/databricks/unity-gateway/pull/2683)

A capability probe timeout escaped the public CLI error handler as TimeoutExpired. The probe now reports an actionable RuntimeError and never launches Desktop on that failure.
