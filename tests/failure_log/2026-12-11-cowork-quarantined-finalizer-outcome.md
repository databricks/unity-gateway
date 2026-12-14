- date: 2026-12-11
- test: `tests/test_macos_cowork_harness.py::test_finalizer_preserves_only_correlated_failed_quarantine_after_safe_cleanup`
- kind: caught regression
- PR: #2274

Desktop death after an idle failed quarantined check failed the unsoftened finalizer. Correlate the saved handoff with its original result and workflow failed-quarantine decision; soften only terminal health after confirmed stop and state removal. Passed checks, unknown evidence, strict mode and cleanup failures remain fatal.
