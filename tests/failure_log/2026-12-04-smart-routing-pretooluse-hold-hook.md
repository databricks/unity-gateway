- date: 2026-12-04
- test: `tests/test_claude_smart_routing_v2.py::TestV2Launch::test_restores_model_captured_immediately_before_switch`, `tests/test_claude_smart_routing_v2.py::TestV2Launch::test_subagent_only_launch_skips_first_prompt_routing`, `tests/test_claude_smart_routing_v2.py::TestSubagentRouting::test_mod_replaces_legacy_pretooluse_hook_and_preserves_user_hooks`, `tests/test_claude_windows_smart_routing.py::test_windows_subagent_routing_uses_native_binary_without_unix_imports`
- kind: change detector
- PR: #2106

What failed: each test asserted that enabling smart routing installs no
`PreToolUse` settings hook at all (routing moved to the native mod), so
`"PreToolUse" not in settings["hooks"]` and an exact ucode-free
`PreToolUse` list broke when the poll-hold feature intentionally added a
managed `PreToolUse`/`PostToolUse` pair for routed subagents.

What changed: the assertions now check the property the tests were guarding
— routing itself still has no settings hook (no `route-subagent` command
survives) and user-defined hooks are untouched — while accepting exactly one
ucode `PreToolUse` group: the poll-hold hook with its matcher and timeout.
