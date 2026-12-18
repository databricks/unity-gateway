- date: 2026-12-18
- test: `tests/test_ug_review_bot.py::test_completeness_recognizes_prefixed_diagnostics`
- kind: caught regression
- PR: #2548

The completeness step in `.github/workflows/ug-review.yml` ignored structured
filter diagnostics after a timestamp or ANSI reset, so a failed filter could
pass and valid response metadata was lost. It now finds the diagnostic marker
within the line. Regression cases cover both prefixes, failed filters and valid
zero-removal responses, including retained stop reason and usage.
