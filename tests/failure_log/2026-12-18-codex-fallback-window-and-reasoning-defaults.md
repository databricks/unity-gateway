- date: 2026-12-18
- test: `tests/test_codex_catalog.py::test_generic_non_gpt_uses_conservative_ordinary_tool_defaults`
- kind: change detector
- PR: #2559

Unknown-model Codex fallback metadata changed from a 32,768-token window and `none`-only
reasoning to a 1,048,576-token window and `low`/`medium`/`high` reasoning with a `medium` default.
This test and the fallback assertions in `test_missing_gpt_uses_generic_compatibility_metadata`,
`test_provider_prefixed_gpt_fallback_preserves_service_identity`,
`test_destination_identity_overrides_misleading_gpt_service_name`,
`test_unresolved_destinations_warn_without_guessing_metadata` and
`test_unknown_uc_names_do_not_infer_gpt_or_hosted_capabilities` hard-coded the old values.
They now reference `catalog._DEFAULT_CONTEXT_WINDOW` and expect `medium`; `gpt-4o` still
expects `none`.
