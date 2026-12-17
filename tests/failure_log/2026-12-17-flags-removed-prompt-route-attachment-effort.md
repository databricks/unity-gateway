- date: 2026-12-17
- test: `tests/test_smart_routing_config.py::test_smart_routing_config_precedence`, `tests/test_smart_routing_config.py::test_codex_uses_expected_presets`, `tests/test_smart_routing_config.py::test_enabled_version_selects_shared_preset_over_legacy_flags`, `tests/test_claude_smart_routing_v2.py::test_price_refresh_join_timeout_follows_the_prompt_route_gate`, `tests/test_agent_claude.py::test_configure_default_version_is_the_launch_default`
- kind: change detector
- PR: #2475

The tests pinned the preset grid and the default with the three opt-in flags
(`ENABLE_SMART_ROUTING_EFFORT`, `ENABLE_SMART_ROUTER_PROMPT_ROUTE`,
`ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT`) as preset keys. The flags are removed
entirely and the three behaviors became revision-scoped capabilities carried by
new preset names — `subagent_orch_v3`, `subagent_orch_v1_blind_subagent_model`,
`subagent_only_v2`, `subagent_orch_v0_router_policies_v2`,
`first_prompt_and_subagent_orch_v1`, and the capable default
`subagent_orch_savings_v2_blind_subagent_model` (the savings stem's shipped
`_v1` keeps its origin/main behavior) — through one internal table,
`_CAPABILITY_REVISIONS`, keyed by the session's selected revision. The launch
records the revision beside the session controls; hooks read that record, and
anything still inside its launch (the prompt predicate, the print-mode
pre-launch route, Cowork's configure-time capture) uses its own scoped selection
so a nested launch never reads its parent's. Every `_v0` name, and every
no-selector session, keeps exactly its origin/main behavior, including the
launch-hold prompt routing a pin or print run does not gate. The grid, price
wait, and default pin now assert the final design; the sibling entry
`2026-12-17-revision-record-and-gates.md` holds the launch and gate coverage.
