- date: 2026-12-22
- test: `tests/test_claude_mod.py::test_plugin_contains_mod_entry_point`
- kind: change detector
- PR: #2476

The plugin now ships the shared usage module alongside its entry point. The generated-plugin contract checks its presence and byte-for-byte contents.
