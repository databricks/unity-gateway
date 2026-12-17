- date: 2026-12-05
- test: `tests/test_macos_cowork_harness.py::test_session_command_timing_is_correlated_without_recording_arguments`
- kind: change detector
- PR: #2141

The PR identifies the investigated CI run; the optimization is in PR #2153.

Follow-up diagnostics now include fixed submission-operation boundaries. The timing test
expects those additional boundaries while preserving correlation and argument-redaction checks.
