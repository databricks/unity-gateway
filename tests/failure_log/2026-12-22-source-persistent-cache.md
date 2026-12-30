- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_prompt_route_refresh_keeps_persistent_custom_prices_on_outage`
- kind: change detector
- PR: #2637

The test populated and revalidated a hosted billing alias. It now verifies the same persistent-cache outage behavior with an own price and no metadata request.
