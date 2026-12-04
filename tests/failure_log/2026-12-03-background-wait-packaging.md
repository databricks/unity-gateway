- date: 2026-12-03
- test: `test_claude_mod.py::test_plugin_contains_mod_entry_point`
- kind: change detector
- PR: #2037

The plugin now ships the background-wait module. The packaging assertion includes
that file and verifies its bytes match the source, retaining the complete manifest check.
