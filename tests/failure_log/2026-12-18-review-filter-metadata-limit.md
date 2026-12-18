- date: 2026-12-18
- test: `tests/test_ug_review_bot.py::test_completeness_checks_responses_after_the_retention_limit`
- kind: caught regression
- PR: #2548

The workflow rejected a valid review when more than 128 filter responses were
logged. It now checks every response while retaining at most 128 redacted
records. A failed, unknown or malformed response after the limit still fails
completeness. The report records the response count and metadata truncation.
The regression is in `.github/workflows/ug-review.yml`.
