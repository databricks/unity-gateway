- date: 2026-12-24
- test: `tests/test_codex_desktop_controls_recovery.py::test_observer_replace_failure_keeps_stream_and_other_root_usable`
- kind: caught regression
- PR: [#2683](https://github.com/databricks/unity-gateway/pull/2683)

An OSError replacing one root controls file terminated the native reader and discarded the thread response. Observer failures now invalidate only the affected owned context and keep native traffic plus other roots usable.
