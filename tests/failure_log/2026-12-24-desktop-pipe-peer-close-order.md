- date: 2026-12-24
- test: `tests/test_codex_desktop_controls.py::test_stdio_bridge_intercepts_native_controls_and_drains_on_native_exit`, `tests/test_codex_desktop_controls_recovery.py::test_observer_replace_failure_keeps_stream_and_other_root_usable`, `tests/test_codex_desktop_controls_recovery.py::test_invalid_child_id_does_not_break_bridge_or_become_owned`
- kind: test bug
- PR: #2683

Windows faulthandler stacks in CI run 51521493162 identify these tests blocked
closing read streams while reader threads still waited on open write peers.
Both fixture implementations now close every write peer first, join the bridge
and their own readers with bounded waits, assert those threads exited, then close
read streams. All existing behavior assertions remain; production I/O and job
timeouts are unchanged. Linux checks cannot establish the next Windows result.
