- date: 2026-12-23
- test: `tests/test_smart_routing_config.py::test_default_preset_attaches_the_policy_layer`, `tests/test_smart_routing_config.py::test_enabled_version_selects_shared_preset_over_legacy_flags`, `tests/test_smart_routing_config.py::test_default_version_reports_blind_orchestration_inside_the_launch_scope`, `tests/test_agent_claude.py::TestAutoConfigurationCleanup::test_configure_default_version_is_the_launch_default`, `tests/test_codex_smart_routing_v2.py::test_codex_session_routing_under_default_and_auto_versions`, `tests/test_claude_smart_routing_v2.py::test_price_refresh_join_timeout_follows_the_prompt_route_gate`, `tests/test_codex_owner_contract.py::test_v0_revision_with_a_routing_launch_makes_no_router_call`, `tests/test_smart_routing_config.py::test_only_savings_presets_enable_accounting_over_inherited_flags`
- kind: change detector
- PR: #2670

`DEFAULT_ENABLED_VERSION` moved from `subagent_orch_savings_v1_blind_subagent_model` to
`subagent_orch_v0_router_policies_v2`, so a launch with routing on and no selector now has savings,
routed effort, the prompt route and attachment context on, and the subagent model visible.
These tests pinned the old default's resolved flags or its list of savings revisions. They now assert the new default's flags; the
price-refresh and no-router-call tests name the savings v1 revision explicitly so its behavior
stays covered. Routing on/off selection is unchanged.
