- date: 2026-12-16
- test: `tests/test_codex_savings.py::test_custom_services_price_completed_native_usage_after_background_refresh`
- kind: change detector
- PR: #2475

The test's fake rates endpoint answered under the custom services' destination
spellings (`system.ai.databricks-<model>`) alone. The live endpoint-rates API
carries each hosted model only under the alias-stripped spelling
(`system.ai.claude-opus-5-5` answers; `system.ai.databricks-claude-opus-5-5`
returns no entry), which is why a catalog-qualified Claude root stayed unpriced
and the prompt-time delegate gate exited without a verdict. The refresh queries
both spellings — through the `queryEndpointRates` POST on main's #2452
transport, and through the `batchGet` GET while the query endpoint's
server-side flag is off — and the test's fakes answer only under the
alias-stripped spelling (the query one) or assert both spellings in the
fallback URL, matching the live API, with the custom service still priced
through its destination.
