- date: 2026-12-18
- test: `tests/test_cloud.py::test_saved_codex_shortcut_reopens_without_hooks_and_keeps_its_claim`
- kind: caught regression
- PR: #2491

A saved Codex shortcut reinstalled bookmark hooks even though the picker did not, prompting for
hook approval on reopen. Both paths now skip hooks while retaining the conversation claim.
