- date: 2026-12-04
- test: `tests/test_cowork_routing.py::test_unsupported_routing_inventory_keeps_workspace_skill_sync`
- kind: change detector
- PR: #2066

The test pinned Cowork routing's over-limit failure: a profile above 128 models
raised and skipped routing. The PR caps Desktop candidate lists with the shared
`routing.capped_route_models` helper the CLI already uses, so oversized
inventories now route 128 candidates with the highest-versioned Claude family
member preferred. The rewritten test (`test_oversized_routing_inventory_keeps_workspace_skill_sync`)
still verifies workspace skill sync and now asserts the truncated candidate
list; an empty profile remains the only routing-disabling inventory.
