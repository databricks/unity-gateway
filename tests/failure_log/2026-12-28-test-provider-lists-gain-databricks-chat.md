- date: 2026-12-28
- test: `tests/test_opencode_family.py::TestSharedAuthPlugin::test_plugin_manages_exactly_the_provider_keys[v1]`
- kind: change detector
- PR: #2722

The test lists every provider ug manages for OpenCode and Kilo. Grok and Amazon Ergo now have their own
`databricks-chat` provider, so the expected list gained it; `[v2]` and `[kilo]` failed the same way.
So did the admin allow-list tests that name every provider: `TestKiloProviderAllowLists` in
`tests/test_managed_resolve.py`, and the whitelist tests in `tests/test_published_agent_config.py`. They
still check that sign-in refresh and the allow-list cover every managed provider.
