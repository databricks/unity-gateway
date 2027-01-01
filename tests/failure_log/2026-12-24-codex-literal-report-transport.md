- date: 2026-12-24
- test: `tests/test_codex_smart_router_logs.py::test_native_report_transport_keeps_literal_unicode_and_original_report`
- kind: pending investigation
- PR: #2683

A native logs reply changed box borders and padding despite a successful tool
result. The tool text represented box characters as JSON Unicode escapes. Emit
literal Unicode in the JSON text and explicitly require copying report characters
without redrawing. Empty/populated transport regressions preserve the exact report
value. Native reply fidelity remains unverified until the next real UI run.
