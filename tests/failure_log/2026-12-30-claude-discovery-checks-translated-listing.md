- date: 2026-12-30
- test: `tests/test_databricks.py::TestListModelProviderServices::test_claude_includes_anthropic_and_usable_bedrock`, `tests/test_databricks.py::TestModelProviderServicesCache::test_one_call_serves_every_agent`, `tests/test_agents_init.py::TestResolveProviderModels::test_translated_provider_pins_only_what_the_gateway_serves_on_messages`, `tests/test_agents_init.py::TestResolveProviderModels::test_translated_provider_the_gateway_serves_nothing_from_is_refused`, `tests/test_agents_init.py::TestResolveProviderModels::test_translated_provider_with_all_targets_pins_a_served_model`
- kind: change detector
- PR: #2833

Claude discovery now lists an OpenAI or Azure OpenAI service only when the gateway's Anthropic
listing serves one of its models, and launch reuses that listing. The discovery tests answered every
request with the service listing, so the OpenAI service's Anthropic listing came back empty and the
service was hidden, which is the intended behavior. They now serve a model on that listing, and the
cache test also checks that only Claude asks for it, once. The launch tests stubbed the listing
function that launch no longer calls directly; they now stub the shared listing it goes through,
with the same served models and assertions.
