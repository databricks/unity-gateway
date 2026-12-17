- date: 2026-12-08
- test: `tests/test_cli.py::TestRevert::test_desktop_revert_failure_is_actionable`
- kind: caught regression
- PR: #2231

The Desktop cleanup result now includes Codex routing, but revert labeled every
result and recovery instruction as a Claude Desktop failure. Report the aggregate
as Desktop integrations and retain component-specific warnings for the actual
failure. Existing revert cases check failure recovery, retained workspace state,
and skipped cleanup under the corrected user-visible label.
