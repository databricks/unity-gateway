- date: 2026-12-18
- test: `tests/test_ug_review_bot.py::test_completeness_rejects_filter_failures`
- kind: caught regression
- PR: #2548

The workflow accepted a reported filter failure when a timestamp or ANSI prefix
preceded its marker. The failure search no longer requires the marker to begin
the line. Both cases fail against the previous workflow and pass with the fix.
The affected code is `.github/workflows/ug-review.yml`.
