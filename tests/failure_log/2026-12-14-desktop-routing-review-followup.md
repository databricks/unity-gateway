- date: 2026-12-14
- test: `tests/test_codex_desktop_routing.py::test_real_native_payload_routes_using_transcript_and_preserves_input`, `tests/test_ci_live_contract.py::test_required_rollup_preserves_readiness_and_cancellation`
- kind: test bug
- PR: #2231

The newly added follow-up assertions first read urllib's capitalized header dictionary with a
mixed-case key and predicted that a ready PR's required-e2e rollup would skip after upstream
cancellation. Both were test errors: urllib normalizes header keys, and the rollup deliberately
uses `always()` so a ready PR still evaluates cancelled dependencies. The assertions now use
lowercase header keys and expect the ready/cancelled rollup to run.

Historical: the named Desktop case is absent and the independent CI repair is outside this change.
