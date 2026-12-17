- date: 2026-12-07
- test: `tests/test_smart_routing_config.py::test_smart_routing_config_precedence`, `tests/test_smart_routing_config.py::test_agent_config_selection_and_session_precedence`, `tests/test_smart_routing_config.py::test_claude_only_versions_turn_codex_routing_off`, `tests/test_smart_routing_config.py::test_subagent_model_display_version_precedence_and_restoration`
- kind: change detector
- PR: #2204

ROUTER_POLICIES_VERSION joined SMART_ROUTING_ENV_KEYS, so every preset resolves it
explicitly and the resolved-environment grids now carry the new key (plus the new
router-policies presets). The expected grids and the one monkeypatched preset dict were
updated to match; the precedence and restore semantics the tests guard are unchanged.
