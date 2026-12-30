- date: 2026-12-17
- test: `tests/test_codex_smart_routing_v2.py::TestLaunchCodex::test_v2_pre_tool_hook_uses_current_model`
- kind: change detector
- PR: #0000

The test selected the router hook by its generic `codex-router-hook` prefix, which now also matches the wait hook. It filters on `codex-router-hook route-subagent` to keep checking the spawn route.
