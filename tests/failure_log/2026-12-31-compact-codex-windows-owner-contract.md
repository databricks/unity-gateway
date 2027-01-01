- date: 2026-12-31
- test: `tests/test_compact_codex_hook.py::test_routed_codex_hook_keeps_compact_context[2300-x-1600-separators-True]`
- kind: caught regression
- PR: #2829

With a long Windows path and 1,600 extra contract characters, the expanded spawn guidance pushed the JSON-escaped hook over its 9,000-byte budget. Shortening the workflow kept the marked owner contract and full path in the hook.
