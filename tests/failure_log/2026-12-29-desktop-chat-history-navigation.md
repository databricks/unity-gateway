- date: 2026-12-29
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_session_commands`
- kind: test bug
- PR: #2683

Run 52554944769 completed the independent chat's on-status receipt, then timed out
waiting for the original chat's off-status after a tab-switch shortcut. The pinned
UI exposes Back/Forward buttons and menu items separately from Previous/Next Tab.
The correct parent transcript was selected in this run.

Use the visible Back/Forward buttons for conversation history instead of the tab
shortcuts. Preserve the original new-chat action, fresh native-thread receipts,
exact state/model assertions, routing failures and whole-settings comparisons.
Local contract checks cannot establish native UI navigation; CI must verify it.
