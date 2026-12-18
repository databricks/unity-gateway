- date: 2026-12-18
- test: `tests/test_ug_review_bot.py::test_completeness_rejects_an_unverified_filter_contract`
- kind: caught regression
- PR: #2548

The workflow accepted a complete result with no recognized failure marker even
when the configured CLI version had no verified filter-output contract. The
configured version now controls both installation and the completeness guard.
An unknown or missing version fails while retaining safe diagnostics and usage.
The regression is in `.github/workflows/ug-review.yml`.
