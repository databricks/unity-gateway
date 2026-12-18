- date: 2026-12-15
- test: `tests/test_cli.py::TestBudgetRecommendationAtLaunch::test_no_recommendation_is_read_once_per_launch`
- kind: caught regression
- PR: #2414

A Genie PAT check was placed in the root callback instead of configure. Moving it into configure restores the original launch path and rejects invalid setup before writes.
