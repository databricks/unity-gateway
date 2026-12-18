- date: 2026-12-16
- test: `tests/test_codex_owner_contract.py::test_prompt_route_revision_routes_the_root`
- kind: change detector
- PR: #2462

The Claude case asserted the delegate instruction, which promises a brief attach. The
revision inherits ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI=0, which the mod never rewrites, so the
hook now answers with the full-brief instruction. The test now asserts that instruction for
both agents; the attach path is covered by test_claude_attach_promise_follows_the_permission_mode.
