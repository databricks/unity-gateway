- date: 2026-12-17
- test: `tests/test_codex_smart_routing_v2.py::test_only_the_root_hint_tells_it_to_close_returned_children`
- kind: change detector
- PR: #0000

Codex multi-agent v2 exposes no `close_agent` tool (rust-v0.177.1 `spec_plan.rs` `required_child_management_tool_names`) and evicts idle children itself, so the v2-only root hint no longer tells roots to close children. The test, which pinned that text, is deleted. The launched-hint assertion changed from `("close_agent" in hint) == (key == "root_agent_usage_hint_text")` to `"close_agent" not in hint`, and the assertion on the removed `CODEX_V2_ROOT_SLOT_GUIDANCE` constant was dropped.
