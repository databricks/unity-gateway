- date: 2026-12-30
- test: `tests/test_e2e.py::TestModelProviderServicesDiscovery::test_tool_filter_matches_provider_type`
- kind: test bug
- PR: #2833

The live test listed each OpenAI and Azure OpenAI service a second time and expected discovery's
result to match. Only a listing that serves a model is cached, so a transient failure on one call
and an empty answer on the other would give different sets and fail the test without a bug. The
test now checks what discovery promises: services other than OpenAI and Azure OpenAI match the
usable set, and every OpenAI or Azure OpenAI service it keeps is either named in its warning or
served, which a second call reads from the cache.
