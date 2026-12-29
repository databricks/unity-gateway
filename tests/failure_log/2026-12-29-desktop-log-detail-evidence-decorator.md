- date: 2026-12-29
- test: `tests/test_codex_desktop_evidence.py::test_desktop_log_detail_evidence_matches_requested_decision_id`
- kind: test bug
- PR: #2683

The parameterization for the adjacent literal-report test was initially attached to the new detail-ID test. The decorator now stays with the report-format matrix, and the focused evidence suite passes.
