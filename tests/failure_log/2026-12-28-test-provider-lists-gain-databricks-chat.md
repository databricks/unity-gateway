- date: 2026-12-28
- test: `tests/test_opencode_family.py::TestSharedAuthPlugin::test_plugin_manages_exactly_the_provider_keys`,
  four `TestKiloProviderAllowLists` tests in `tests/test_managed_resolve.py`, and in
  `tests/test_published_agent_config.py` both `test_the_admin_list_is_written_as_each_providers_whitelist`,
  `test_unsupported_only_list_replaces_an_installed_list_with_deny_all` and
  `test_model_list_writes_provider_whitelists`
- kind: change detector
- PR: #2722

These tests list every provider ug manages for OpenCode and Kilo. Grok and Amazon Ergo now have their
own `databricks-chat` provider, so the expected lists gained it. The tests still check that sign-in
refresh and the admin allow-list cover every managed provider.
