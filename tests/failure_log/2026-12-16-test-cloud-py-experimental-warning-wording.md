- date: 2026-12-16
- test: `tests/test_cloud.py::test_every_command_warns_that_ug_cloud_is_experimental`, `tests/test_cloud.py::test_experimental_warning_stays_off_stdout`
- kind: change detector
- PR: #2450

The tests pinned the exact wording and panel framing of the experimental warning, which
`ug cloud` intentionally toned down to one dim stderr line (`PREVIEW_NOTICE`). The
replacement tests assert the new contract instead of the old text: the notice is a single
line, appears exactly once per invocation, stays on stderr, is absent from `--help`, and is
suppressed under `UCODE_QUIET_STARTUP`.
