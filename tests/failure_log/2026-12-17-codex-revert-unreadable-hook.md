- date: 2026-12-17
- test: `tests/test_codex_desktop_routing.py::test_revert_continues_other_cleanup_if_hook_is_unreadable`
- kind: test bug
- PR: #2231

The fixture injected a read error for a nonexistent file. Revert skips an empty
installation without creating a hook lock, so the scenario now starts with an
existing hook file and fails its read.
