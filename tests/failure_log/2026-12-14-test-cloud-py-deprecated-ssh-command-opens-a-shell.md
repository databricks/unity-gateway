- date: 2026-12-14
- test: `tests/test_cloud.py::test_deprecated_ssh_command_opens_a_shell_with_a_warning`
- kind: change detector
- PR: #2400

Removed, not fixed: `ug cloud ssh` was a hidden deprecated alias that never shipped. It is now refused as an unknown command by the parametrized refusal test.
