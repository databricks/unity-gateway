- date: 2026-12-24
- test: `tests/test_integration_contract.py::test_latest_harness_runs_the_newest_signed_chatgpt_app`
- kind: change detector
- PR: pending

The harness-latest coverage assertion listed the old four macOS journeys. The requested
in-session command journey intentionally expands that set. Add it to the expected native
coverage without removing the original inference, routing, personal opt-in or MCP journeys.
