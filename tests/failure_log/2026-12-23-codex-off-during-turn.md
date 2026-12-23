- date: 2026-12-23
- test: `tests/test_smart_router_feedback.py::test_native_off_requires_explicit_skill_command_in_current_turn`, `tests/test_smart_router_feedback.py::test_native_off_waits_for_correlated_reply`
- kind: caught regression
- PR: #1751

The native command check introduced in #1751 recognized only `turn/start`.
Codex sends `turn/steer` when the user presses Enter during an active turn.
The launcher now waits for Codex to acknowledge the expected turn before
accepting the off command and discards pending steers when that turn ends.
