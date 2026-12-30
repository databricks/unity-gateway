- date: 2026-12-30
- test: `tests/test_agents_init.py::TestResolveProviderModels::test_translated_provider_the_gateway_serves_nothing_from_is_refused`
- kind: change detector
- PR: #2833

This test pinned that `ug claude --provider` refuses an OpenAI service whose Anthropic listing
fails, and the exact wording of the refusal when the listing serves nothing. A failed listing says
nothing about the service's declared targets, so launch now warns and keeps them, which is the
intended behavior, and the refusal now tells the user what to do. The failure case now uses an
allow-all service with no declared targets, which still has nothing to pin and is refused with the
listing's reason; a new test covers the warning and fallback.
