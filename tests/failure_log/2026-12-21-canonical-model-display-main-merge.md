- date: 2026-12-21
- test: `tests/test_smart_router_logs_cli.py::test_non_cowork_cli_names_the_canonical_model_not_the_catalog_display_label`
- kind: change detector
- PR: #2497

Merging `main` added an EFFORT column to the Smart Router logs table, which narrows the MODEL
column, and the route output now always carries a `decision_id`. The raw 25-character model
name in the first test no longer fit its column, and
`tests/test_smart_routing_canonical_model.py::test_claude_subagent_route_hands_the_canonical_model_to_the_mod`
compared the whole route output. The first test now uses a shorter model id and the second
asserts only the model and canonical name it is about.
