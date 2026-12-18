- date: 2026-12-17
- test: `tests/test_smart_router_logs_cli.py::test_table_shows_header_and_row_with_the_canonical_model`
- kind: change detector
- PR: #2497

Smart Routing used to show a model by stripping `system.ai.` and `databricks-` from the id it
offered the router, which misnames a custom model service or Model Provider Service. Displays
now show the `canonical_model` that `routes:select` returns and, from an older server, the
offered id with only the Anthropic gateway alias decoded. The tests that pinned the stripped
spelling failed on that correct change and were updated to pin the canonical name and the
unmodified fallback: `test_table_shows_header_and_row_with_stripped_model_prefix` (renamed),
`test_codex_table_and_detail_show_numeric_desktop_aliases_readably`,
`test_detail_renders_all_fields_and_marks_selected`,
`test_json_projects_decoded_names_without_changing_identity_or_history`, the markdown and
validation detail tests in `tests/test_smart_router_logs_cli.py`, the alias and layout tests in
`tests/test_smart_router_session_log.py`, `test_cowork_logs_list_and_detail_remain_readable_after_off`,
and the Claude mod's `subagent-routing`, `routing-logs`, `orchestrator-brief-hardening` and Cowork
display TypeScript tests, whose router fixtures now carry `canonical_model`.
