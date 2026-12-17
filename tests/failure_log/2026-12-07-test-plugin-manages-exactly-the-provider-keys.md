- date: 2026-12-07
- test: `tests/test_opencode_family.py::TestSharedAuthPlugin::test_plugin_manages_exactly_the_provider_keys[v1]`
- kind: change detector
- PR: #2205

The test pinned the exact list of provider ids that the auth plugin and `PROVIDER_KEYS` manage:
`databricks-anthropic`, `databricks-google` and `databricks-oss`. The plugin now also manages
`databricks-openai`, so the test failed; `[v2]` and `[kilo]` failed the same way. The expected
list gained `databricks-openai`, and the test still checks that the plugin manages exactly the
provider keys.
