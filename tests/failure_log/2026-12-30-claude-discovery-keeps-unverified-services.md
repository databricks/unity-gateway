- date: 2026-12-30
- test: `tests/test_databricks.py::TestClaudeDiscoveryOfTranslatedServices::test_a_failed_listing_keeps_the_service_with_a_warning` (was `test_a_failed_listing_hides_the_service`), `tests/test_e2e.py::TestModelProviderServicesDiscovery::test_tool_filter_matches_provider_type`
- kind: change detector
- PR: #2833

Claude discovery hid an OpenAI or Azure OpenAI service whose Anthropic listing failed or timed out,
while launch on the same service warned and continued. A transient failure then hid a usable
service from `ug configure` with no explanation. Discovery now keeps such a service and prints one
warning, so it matches launch; a listing that succeeds but serves none of the service's models still
hides it. The unit test asserted the old hiding and now asserts the service is kept and named in
the warning, while the allow-all service with an empty listing stays hidden. The live test re-derived
the rule from the listing with different retries; it now asks `claude_translated_targets` with
discovery's timeout and expects a service whose listing failed to be kept.
