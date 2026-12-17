- date: 2026-12-15
- test: `tests/test_published_agent_config.py::TestGlobalCli::test_preview_relay_provider_requires_cached_token_to_classify`
- kind: test bug
- PR: #2420

At 140 terminal columns, Rich wrapped the phrase `previewing this configuration`, so an exact substring assertion failed although the preview returned the expected missing-cached-credential error and exit code. Normalize output whitespace for the credential guidance assertion. The test still verifies the error code and that dry-run writes nothing.
