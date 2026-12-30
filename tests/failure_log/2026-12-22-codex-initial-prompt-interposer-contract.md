- date: 2026-12-22
- test: `tests/test_codex_metadata.py::test_native_skill_off_remains_available_with_feedback_required`
- kind: caught regression
- PR: #2651

Direct native-TUI dispatch for initial argv prompts removed the interposer's native
off tool, current user-instruction capture, per-turn routing state and validation
lifecycle. Restore that interposer for all supported initial prompts. Forward native
config to its engine and preserve model/profile pins before default-model injection.
Attached -mMODEL and -m=MODEL now reach the shared explicit-model gates. Component
wire tests cover feedback-required off, fresh user instructions and on/off metadata;
new CI journeys assert the corresponding actual gateway requests.
