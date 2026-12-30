- date: 2026-12-30
- test: `tests/test_ci_unit_shard.py::test_state_reader_allows_replacement_while_its_snapshot_is_open`
- kind: caught regression
- PR: #2683

Windows shard42 in run52561143480 failed before collecting a test. Its worker's
first atomic status update raised WinError32 in file replacement; config_io
wrapped the sharing violation in RuntimeError, which escaped the worker's
error handler. The retained status stayed launching until the deadline.

Read binary snapshots through the existing Windows shared-delete opener,
preserving byte bounds and path checks. Handle config_io's documented
RuntimeError as a failed worker status when that terminal update can be saved.
This adds no write retry, deadline extension, raw-log artifact or test exemption.

A real-file regression replaces state while the actual reader handle is open;
it checks the old reader's complete snapshot and the new path's complete state.
The writer-error regression fails before the fix and passes afterwards on Linux.
Windows-specific sharing semantics require the next native CI result. This
diagnosis does not establish causes of earlier artifactless hangs or resolve
the separate macOS routing and settings failures.
