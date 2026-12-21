- date: 2026-12-18
- test: `tests/test_ug_review_bot.py::test_completeness_reports_invalid_result`
- kind: caught regression
- PR: #2548

A truncated result raised `JSONDecodeError`, and a JSON list raised
`AttributeError`, instead of the workflow's actionable error annotation. Both
cases fail against the prior script; missing and empty results already passed.
The completeness script now catches read/decode errors and rejects a non-object
result with an annotation directing the reader to the workflow logs. The fix is
in `.github/` workflow code and does not admit an incomplete review.
