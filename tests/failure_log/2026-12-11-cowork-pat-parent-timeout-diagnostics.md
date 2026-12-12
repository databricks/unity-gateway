- date: 2026-12-11
- test: `tests/test_macos_cowork_harness.py::test_pat_parent_timeout_saves_only_allowlisted_diagnostics`
- kind: caught regression
- PR: #2274

The 60-second parent could truncate the three-attempt DNS-only creation allowance and lost child progress. Allow 120 seconds and retain only structured phase, attempt, elapsed and error-class evidence. Creation timeouts remain ambiguous and are never blindly retried.
