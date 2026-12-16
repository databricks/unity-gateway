- date: 2026-12-16
- test: `tests/test_workspace_selection.py::TestEndpointRatesTransport::test_repeated_names_and_host_scoped_workspace_headers`
- kind: change detector
- PR: pending

`fetch_endpoint_rates` now tries `POST /api/ai-gateway/v2/endpoint-rates:queryEndpointRates`
first and falls back to the `batchGet` GET only while the query endpoint's server-side flag is
off (it answers 404/NOT_FOUND until then). The tests that pinned the GET-only request flow
failed on that correct change, and the fixes were in the tests:
`tests/endpoint_rates_transport.py` serves the query POST (404/NOT_FOUND by default, so default
uses still exercise the fallback), `TestEndpointRatesTransport` asserts both requests
(the two CONNECT tunnels, the POST body, and the GET that drops non-`system.ai` names),
`tests/test_claude_smart_routing_v2.py::test_savings_refresh_failure_preserves_cache_and_reports_fallback`
answers the query POST with 404 to keep the batchGet failure modes under test, and the
`tests/test_codex_savings.py` rate fixtures serve or fall back from the query POST
(`test_orchestrated_app_server_does_not_wait_for_trickling_prices` gained a 404 `do_POST`
so the trickling GET is still the response under test).
`tests/native_claude/test_savings_launch.py::_assert_rates_request` gained the POST assertions.
