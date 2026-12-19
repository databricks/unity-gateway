- date: 2026-12-18
- test: `tests/test_cloud.py::test_saved_codex_shortcut_reopens_without_hooks_and_keeps_its_claim`
- kind: change detector
- PR: #2491

A saved Codex reopen now updates its bookmark through the wrapper; the replacement test retains
the exact native-session claim check and checks that the wrapper is used.
