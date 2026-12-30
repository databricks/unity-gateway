- date: 2026-12-30
- test: `tests/test_claude_header_mod.py::test_launch_warns_when_ug_headers_cannot_reach_claude`, `tests/test_claude_header_mod.py::test_launch_without_ug_headers_or_with_an_active_mod_says_nothing`, `tests/test_agent_claude.py::TestClaudeLaunch::test_v2_positional_prompt_uses_first_prompt_routing`
- kind: change detector
- PR: #2809

`ug claude` now adds `ug --header` / `UG_HEADERS` to `ANTHROPIC_CUSTOM_HEADERS` in its launch `--settings`, so only managed settings that set that variable still need the header mod. The warning tests assumed a missing mod always drops the headers, and the routing test pinned the exact keyword arguments of the v2 launch and its settings composer. Both now state the managed-settings condition and the new keywords: `launch_headers` for the composer, and `private_settings` and `scrub_settings` for the v2 launch.
