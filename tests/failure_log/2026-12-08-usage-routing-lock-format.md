- date: 2026-12-08
- test: `tests/test_smart_router_feedback.py` (ruff format check)
- kind: test bug
- PR: #2206

CI's Checks job rejected the unformatted routing-control request in the new
concurrency regression. Applied the configured formatter; assertions and behavior
are unchanged.
