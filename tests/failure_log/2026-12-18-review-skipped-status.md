- date: 2026-12-18
- test: `tests/test_ug_review_bot.py::test_completeness_preserves_skipped_reviews_without_a_filter_log`
- kind: caught regression
- PR: #2548

A skipped review passed the workflow's completeness gate but was presented as
a complete review. The diagnostic report and job summary now preserve skipped
status. A skipped review still needs no log from a filter that never ran.
The regression is in `.github/workflows/ug-review.yml`.
