- date: 2026-12-17
- test: `tests/test_routed_effort_wiring.py` (whole file: `test_routing_effort_follows_registered_flag`, `test_codex_effort_uses_session_override`), `tests/test_smart_routing_effort.py::test_env_gate_off_drops_parsed_effort`, `tests/test_routed_effort_core.py::test_claude_route_record_without_the_effort_preset_changes_nothing`, `tests/test_attachment_context_routing.py::test_installed_resolver_stays_off_without_the_opt_in`, `tests/test_attachment_context_routing.py::test_version_presets_keep_it_off_and_a_session_override_turns_it_on`, `tests/test_codex_owner_contract.py::test_existing_versions_never_route_the_prompt`, `tests/test_codex_owner_contract.py::test_routing_off_makes_no_router_call`, `tests/test_codex_owner_contract.py::test_subagent_only_codex_prompt_gets_the_delegate_instruction`, `tests/test_claude_smart_routing_v2.py::test_claude_subagent_effort_uses_session_override`
- kind: change detector
- PR: #2475

Each test pinned only the deleted flag gate: the routed-effort flag's env wiring and
session-override precedence, the attachment-context opt-in flag, and the version-level
prompt-route flag (a preset's `ENABLE_SMART_ROUTER_PROMPT_ROUTE=0` keeping an orchestrating,
routed session's prompt unrouted — a configuration that no longer exists, since every
orchestrated routed session now routes its prompt). The fix is the deliberate flag removal
itself, so the gate-only tests were deleted rather than updated; `change detector` records
that they failed on a correct change.

The attachment-context opt-in tests also guarded a privacy boundary — which payloads
the resolver's output may reach, and which requests may reach the resolver. That
coverage moved to the tests that remain, and no privacy case is gone: in
`tests/test_attachment_context_routing.py`, routing off sends nothing and the resolver
never sees the prompt (`test_routing_off_sends_nothing_and_runs_no_resolver`), no
resolver installed sends nothing (`test_absent_resolver_leaves_the_body_unchanged`),
non-JSON and oversized payloads send nothing
(`test_payload_that_is_not_plain_json_is_dropped`), a resolver error still routes
without the payload (`test_raising_resolver_routes_without_the_payload`), a revision
without the capability sends nothing on the Codex, Cowork and subagent callers too
(`test_a_revision_without_attachment_context_sends_nothing`,
`test_routed_effort_acceptance_follows_the_revision_record`,
`test_configuration_carries_the_selected_revision`), and a resolver that is not solely
the user's — a group-writable file or directory, a symlinked target directory, or a
foreign owner — is never executed
(`test_a_resolver_not_solely_owned_is_not_loaded`,
`test_a_foreign_owned_resolver_is_not_loaded`). The surviving controls keep their own
tests: routing off through the launch toggles and the session controls file, and the
effort parse and application matrices.

The revision-record design that replaces the flags carries its own coverage:
`tests/test_claude_smart_routing_v2.py::test_managed_launch_records_the_capable_default_for_its_hooks`
and `tests/test_codex_smart_routing_v2.py::test_managed_codex_launch_registers_route_options_for_the_default`
(launches record the selected revision beside the session controls),
`test_pinned_launches_keep_main_behavior_for_shipped_names`,
`test_nested_launch_selection_beats_the_inherited_record`,
`tests/test_codex_owner_contract.py::test_v0_first_prompt_preset_keeps_main_prompt_routing`,
`test_legacy_no_selector_v2_orchestrator_session_routes_prompts`,
`test_v0_revision_with_a_routing_launch_makes_no_router_call` (a pin gates only the
capability-based route; `_v0` presets and no-selector sessions keep main's behavior),
and `tests/test_smart_routing_effort.py::test_routed_effort_acceptance_follows_the_revision_record`
(acceptance follows the record on both agents). Cowork's configure flow captures the
revision in its config, because its Desktop-run hooks have neither a launch env nor a
session record (`tests/test_cowork_routing.py::test_configure_resolves_the_selector_like_the_cli`).
