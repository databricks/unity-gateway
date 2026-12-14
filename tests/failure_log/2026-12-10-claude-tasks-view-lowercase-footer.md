- date: 2026-12-10
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py::TestCujSmartRouting::test_smart_router_preset_routes_first_prompt_then_explicit_native_subagent`, `tests/integration/test_ug_smart_routing_hooks.py` (Claude subagent cases)
- kind: change detector
- PR: #2292

The scheduled harness-latest run on Claude Code 2.1.341
(https://github.com/databricks/unity-gateway/actions/runs/48659506115) failed every Claude case
that waits in `/tasks` (5 in `cujs`, 7 in `managed`) with "TUI did not show Claude's task view
reporting no running tasks within 180s", although each screen showed only completed tasks.
2.1.341 renders the task-list footer as `↑/↓ to navigate · enter to view · esc to close`, and
`_claude_background_task_menu` matched `Enter`/`Esc` case-sensitively. Both task-view footer
matchers now accept either case; the running/scheduled rows still keep the wait open.
