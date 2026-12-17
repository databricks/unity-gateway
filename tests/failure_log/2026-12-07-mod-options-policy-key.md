- date: 2026-12-07
- test: `tests/test_claude_mod.py::test_launch_options_preserve_empty_and_absent_values`, `tests/test_claude_mod.py::test_plugin_contains_mod_entry_point`
- kind: change detector
- PR: #2204

The mod launch options render every SMART_ROUTING_ENV_KEYS entry, so they now include
ROUTER_POLICIES_VERSION; the expected options dict gained the key. The mod's env setters
intentionally do not write the preset-scoped version, so the setters assertion now
excludes that one key; both fixes are in the tests, with the product change (the new env
key) arriving in the same PR.
