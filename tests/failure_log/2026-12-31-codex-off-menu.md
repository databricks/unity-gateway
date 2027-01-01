- date: 2026-12-31
- test: `tests/test_smart_router_feedback.py::test_native_off_requires_explicit_skill_command_in_current_turn`
- kind: caught regression
- PR: #2863

The 14 denial cases across turn/start and turn/steer repeated the command without explaining
that Codex must attach the skill. The denial now explains menu selection before typing off.
The explicit skill and current-turn checks still apply.
