- date: 2026-12-12
- test: `tests/test_claude_smart_routing_v2.py::TestFirstPromptHook::test_first_prompt_hold_writes_pick_and_replay_marker`
- kind: caught regression
- PR: #2330

The first-prompt hold calls the held-pick and replay-marker writers, so removing those helpers from its parent made a successful hold fail with AttributeError. The writers and their identity helpers remain with the hold caller.
