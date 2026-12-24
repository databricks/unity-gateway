- date: 2026-12-24
- test: `tests/test_codex_desktop_controls_recovery.py::test_validation_control_write_failure_never_exposes_an_enabled_root`
- kind: caught regression
- PR: [#2683](https://github.com/databricks/unity-gateway/pull/2683)

A failed write while applying startup validation escaped the observer and killed IPC. The affected root now stays unavailable and cannot expose enabled state or start a later turn.
