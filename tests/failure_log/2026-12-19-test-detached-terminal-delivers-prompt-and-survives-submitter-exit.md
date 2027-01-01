- date: 2026-12-19
- test: `tests/test_cloud.py::test_detached_terminal_delivers_prompt_and_survives_submitter_exit`
- kind: test bug
- PR: #2581

The tmux input test used a session name as a pane name. Target the default pane in the exact session instead.
