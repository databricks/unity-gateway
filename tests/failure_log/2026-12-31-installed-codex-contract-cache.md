- date: 2026-12-31
- test: `tests/test_compact_codex_hook.py::test_compact_codex_hook_fits_and_keeps_routing_contract`, `test_routed_codex_hook_keeps_compact_context`
- kind: test bug
- PR: #2829

Linux and Windows reused an environment with an older installed skill. Ten cases failed on missing execution markers. Include the bundled skills in the environment cache key so the tests exercise the current package.
