- date: 2026-12-11
- test: `tests/test_subagent_audit.py::test_installed_claude_result_hook_honors_controls`
- kind: test bug
- PR: #2288

The subprocess check tried to create the same `.ucode` directory already provided
by the component fixture. Give the subprocess its own home so its installed-hook
audit and session controls are independent of the parent test's configuration.
