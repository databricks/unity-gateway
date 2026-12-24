- date: 2026-12-24
- test: `tests/test_codex_desktop_controls_recovery.py::test_child_binding_failure_does_not_drop_native_notification`
- kind: caught regression
- PR: [#2683](https://github.com/databricks/unity-gateway/pull/2683)

OSError and ValueError while recording an exact child binding discarded its native notification and ended IPC. Native messages now continue without assigning a fallback root or altering unrelated roots.
