- date: 2026-12-30
- test: `tests/test_e2e.py::TestModelProviderServicesDiscovery::test_tool_filter_matches_provider_type`
- kind: change detector
- PR: #2833

This live test expected Claude discovery to list every service the static provider-type filter
accepts. Discovery now also asks the gateway's Anthropic listing about OpenAI and Azure OpenAI
services and hides those it serves none of, which is the intended behavior, so on the test
workspace, whose gateway doesn't translate Messages for them, the OpenAI services dropped out.
The test now applies the same rule through the separate provider listing call.
