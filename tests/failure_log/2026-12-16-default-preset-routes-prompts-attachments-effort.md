- date: 2026-12-16
- test: `tests/test_smart_routing_config.py::test_default_preset_routes_prompts_attachments_and_effort`, `tests/test_smart_routing_config.py::test_smart_routing_config_precedence`, `tests/test_smart_routing_config.py::test_codex_uses_expected_presets`, `tests/test_smart_routing_config.py::test_enabled_version_selects_shared_preset_over_legacy_flags`, `tests/test_claude_smart_routing_v2.py::test_price_refresh_join_timeout_follows_the_prompt_route_gate`
- kind: change detector
- PR: #2475

The tests pinned the default preset (`subagent_orch_savings_v1_blind_subagent_model`) with
routed effort, the per-prompt route and the attachment-context resolver off, so real users
needed opt-in flags for all three. The final PR removes the three flags entirely — no
preset carries them — so routed effort follows routing, the per-prompt route follows the
orchestrator switch, and the attachment resolver follows its installation. The preset
grid, the price-refresh wait and the prompt-route gate tests were updated to the final
behavior; the routed-effort revision names stay accepted as aliases of the base version
each was built on, and the remaining flag-gate-only tests are recorded in the sibling
entry `2026-12-17-flag-gate-tests-deleted.md`.
