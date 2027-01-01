- date: 2026-12-29
- test: `tests/test_codex_adapter_diagnostics.py::test_untrackable_settings_write_stays_incomplete`, `test_settings_request_id_collision_never_reports_complete_idle`
- kind: test bug
- PR: #2683

Two real-pipe component checks observed `ValueError: I/O operation on closed file`
during fixture shutdown. The fixture closed the adapter's output pipes while its
thread could still be flushing the last forwarded message. Close only the peer
input writers first, join the adapter, then close output writers and join readers.
The bounded joins, clean-shutdown assertions and production bridge remain unchanged.
