- date: 2026-12-18
- test: `tests/test_macos_cowork_harness.py::test_task_diagnostics_preserve_report_and_independent_errors`
- kind: test bug
- PR: #2495

The fake process runner returned success for pgrep after its synthetic Desktop had
exited. Real cleanup consequently waited through both ten-second shutdown deadlines,
adding 20 seconds to each diagnostic case and repeatedly exhausting Linux shard 2's
55-second budget even though all 805 tests passed. Return pgrep's no-process status
and assert cleanup has no error. Diagnostic capture, redaction, independent failures,
signal restoration, and production shutdown deadlines stay exercised and unchanged.
