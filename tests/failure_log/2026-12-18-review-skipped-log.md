- date: 2026-12-18
- test: `tests/test_ug_review_bot.py::test_completeness_preserves_skipped_reviews_without_a_filter_log`
- kind: caught regression
- PR: #2548

The workflow rejected a skipped review without an OCR stderr log even though no
filter ran. Skipped reviews again pass without that log; reported filter failures
still fail. The affected code is `.github/workflows/ug-review.yml`, and the test
fails against the previous workflow.
