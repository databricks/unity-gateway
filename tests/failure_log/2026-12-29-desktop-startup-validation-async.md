- date: 2026-12-29
- test: `tests/test_codex_desktop_controls_recovery.py::test_validation_control_write_failure_never_exposes_an_enabled_root`
- kind: change detector
- PR: #2683

The test expected startup model-list validation to finish inside the native thread-start observer. Validation now runs in the background so unrelated app-server events continue; the test awaits the validation task before asserting the failure outcome.
