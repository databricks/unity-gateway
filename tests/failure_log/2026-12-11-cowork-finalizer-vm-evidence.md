- date: 2026-12-11
- test: `tests/test_macos_cowork_harness.py::test_finalizer_preserves_only_correlated_failed_quarantine_after_safe_cleanup`
- kind: caught regression
- PR: #2274

A late Desktop death raised before returning its saved checkpoint, so final cleanup could
preserve quarantine without reading the VM log. Retain the validated checkpoint independently
of liveness and require available current-launch startup-completion evidence before softening.
Real parser/runtime cases reject missing, rotated, unreadable and incomplete logs after cleanup;
valid logs still preserve the failed quarantine outcome, and absent saved state stays benign.
