- date: 2026-12-24
- test: `tests/test_codex_desktop_controls_recovery.py::test_gui_close_with_slow_native_exit_is_clean`
- kind: caught regression
- PR: [#2683](https://github.com/databricks/unity-gateway/pull/2683)

Closing GUI input while native output remained open let the five-second drain TimeoutError escape. Drain timeout now ends the bridge cleanly so normal native process cleanup can run.
