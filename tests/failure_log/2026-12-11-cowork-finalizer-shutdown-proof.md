- date: 2026-12-11
- test: `tests/test_macos_cowork_harness.py::test_finalizer_preserves_only_correlated_failed_quarantine_after_safe_cleanup`
- kind: caught regression
- PR: #2342

A healthy stop with no shutdown marker was classified as terminal VM health and could preserve quarantine. Missing ordered shutdown evidence now remains fatal unless an independent terminal Desktop/VM failure is known. Available VM evidence and cleanup are still required; unavailable evidence keeps its diagnostic without replacing the original failure.
