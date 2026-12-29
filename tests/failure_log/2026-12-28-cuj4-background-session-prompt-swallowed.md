- date: 2026-12-28
- test: `tests/e2e_cuj/test_cuj4_smart_routing.py::TestCujSmartRouting::test_background_claude_session_keeps_its_launch_files_and_routes_after_ug_exits`
- kind: test bug
- PR: #2672

The test failed on every run of its shard, twice per run, with the background session never
completing the delegated task. It passed `--disallowedTools ScheduleWakeup,CronCreate --bg <prompt>`;
Claude's `--disallowedTools` is variadic, so the prompt after `--bg` was taken as a tool name and
the job started idle (`backgrounded · <id> (idle — send a prompt to start)`, empty `intent` in the
job state). Reproduced with the real `claude --bg`: the `--disallowedTools=<tools>` form delivers the
prompt. The test now uses that form.
