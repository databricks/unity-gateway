- date: 2026-12-16
- test: `tests/test_codex_owner_contract.py::test_claude_attach_promise_follows_the_permission_mode`
- kind: change detector
- PR: #2462

The revision case expected an attach for auto and plan mode, but its inherited main TUI setting
(ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI=0) means the mod never rewrites the spawn, so the hook must
promise the full brief. The test now parametrizes the main TUI: hidden (the revision's own
setting) expects the full brief in every mode, and visible (a session control turning the TUI
on) keeps the attach for auto and plan mode.
