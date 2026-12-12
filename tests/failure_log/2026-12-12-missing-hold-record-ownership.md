- date: 2026-12-12
- test: `tests/test_claude_prompt_handoff.py::test_first_prompt_hold_only_owns_its_held_prompt`
- kind: change detector
- PR: #2338

The hold-ownership tests pinned the old default that a live socket with no
record owns any prompt, including after a fallback or a failed record publish.
The hold now publishes a pending state before accepting requests and a failed
state if its first attempt fails. The tests cover both failure paths and verify
that subsequent prompts are not held.
