- date: 2026-12-17
- test: `tests/test_claude_smart_routing_v2.py::test_explanation_roundtrip_does_not_change_subagent_selection`
- kind: change detector
- PR: #0000

The test pinned the exact Claude route response, so it failed when the response started carrying the router's explanation summary, decision id and decision file for the launch receipt. Selection is unchanged. The assertions (parameters object, json-string, matching-direct-identities, matching-nested-identities, matching-direct-and-nested-identities) now expect the added explanation fields.
