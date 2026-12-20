- date: 2026-12-17
- test: `tests/test_codex_remote_savings.py::test_interposer_start_failure_preserves_native_launch`
- kind: caught regression
- PR: #2477

A failed attachment continued with the native terminal but emitted no error metric.
The existing failure test now requires a savings-setup error marked as recovered,
alongside the original native-launch assertion. The new assertion fails without
the metric and passes when the fallback records it.
