- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_off_removes_owned_hook_when_preference_is_unwritable[malformed]`
- kind: caught regression
- PR: #2231

Malformed preferences prevented off from removing its owned user hook. Remove the hook first and report that the preference was not saved.
