- date: 2026-12-07
- test: `tests/test_model_sources.py::TestProviderWildcardCatalogSelection::test_provider_wildcard_uses_tool_catalog`
- kind: change detector
- PR: #2175

The Anthropic cases read the provider header from a prepared request argument removed from the generic HTTP helper. They now check the same provider header through its restored headers argument. Tool-specific catalog selection and resolved model assertions remain unchanged.
