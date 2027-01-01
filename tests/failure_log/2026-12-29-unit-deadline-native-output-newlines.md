- date: 2026-12-29
- test: `tests/test_integration_contract.py::test_unit_deadline_preserves_exit_status_and_output`
- kind: test bug
- PR: #2683

Windows shards 13 and 40 in run 52448946494 failed the exact stdout assertion:
the real child emitted the expected synthetic text with native CRLF, while the
test required LF. Both normal exit statuses were preserved. The lifecycle
`phase` field describes the next active phase; `reported_phase=call` and
`reported_outcome=failed` identify the actual assertion failure. Teardown passed.

Use `os.linesep` for native print output and add a real-child forced-CRLF case
that also runs on Linux. The forced-CRLF cases reproduce both original LF-only
assertion failures before the fix. Keep exact stdout, stderr, and exit-status
checks, with no output normalization. No workflow, process deadline, cleanup,
test-selection, coverage, or production behavior changes.
