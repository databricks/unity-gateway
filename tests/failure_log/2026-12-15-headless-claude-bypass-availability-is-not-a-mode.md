- date: 2026-12-15
- test: `tests/test_claude_launch_settings.py::test_headless_sandbox_claude_keeps_a_permission_mode_the_caller_chose`, `test_headless_sandbox_claude_allow_bypass_still_defaults_to_auto`
- kind: caught regression
- PR: #2400

The existing explicit-mode matrix incorrectly treated `--allow-dangerously-skip-permissions` as selecting bypass mode. The new launch regression failed because no permission mode was passed. Keep the availability flag while supplying the headless Sandbox's auto default; actual mode-selection flags still win.
