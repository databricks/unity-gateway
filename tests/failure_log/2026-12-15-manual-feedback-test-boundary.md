- date: 2026-12-15
- test: `tests/test_smart_router_feedback.py::test_manual_feedback_rejects_malformed_notes`
- kind: test bug
- PR: #2289

Moving malformed-note coverage from the interposer to the collector initially asserted the cancellation result. The collector raises `ValueError` for malformed notes; the interposer translates that failure. Assert rejection at the collector boundary and retain the transport's invalid-choice rollback case.
