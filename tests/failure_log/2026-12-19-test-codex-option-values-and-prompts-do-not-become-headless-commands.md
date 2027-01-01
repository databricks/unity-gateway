- date: 2026-12-19
- test: `tests/test_cloud.py::test_codex_option_values_and_prompts_do_not_become_headless_commands`
- kind: change detector
- PR: #2581

A Codex prompt following a model or profile now starts a detached session. Those cases moved to the submission tests. Option values alone still require a terminal.
