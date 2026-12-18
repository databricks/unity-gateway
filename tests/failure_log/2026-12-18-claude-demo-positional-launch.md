- date: 2026-12-18
- test: `tests/test_agent_claude.py::TestClaudeLaunch::test_v2_positional_prompt_uses_first_prompt_routing`
- kind: change detector
- PR: #2555

The positional prompt test introduced in #434 pinned the complete launcher call.
Adding a session-only demo option broke that assertion. The ordinary launch now
explicitly checks that demo mode is off. Native launch tests cover the enabled path.
