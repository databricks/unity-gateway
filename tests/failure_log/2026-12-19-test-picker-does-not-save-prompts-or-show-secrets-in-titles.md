- date: 2026-12-19
- test: `tests/test_cloud.py::test_picker_does_not_save_prompts_or_show_secrets_in_titles`
- kind: change detector
- PR: #2581

The prompt now starts a detached terminal. The fake SSH client records its metadata and reports the terminal as live, so the test still checks that prompts stay private.
