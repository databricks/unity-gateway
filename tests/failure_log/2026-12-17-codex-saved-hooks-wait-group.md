- date: 2026-12-17
- test: `tests/test_codex_smart_routing_v2.py::TestLaunchCodex::test_v2_pre_tool_hook_leaves_saved_hooks_to_codex`
- kind: change detector
- PR: #0000

The test asserted a single configured PreToolUse group. It now expects two: the spawn routing matcher is unchanged, and the new `^(?:multi_agent_v\\d+__)?wait_agent$` group follows it.
