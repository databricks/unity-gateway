- date: 2026-12-17
- test: `tests/test_claude_smart_routing_v2.py::test_gateway_wrappers_and_context_hint_preserve_valid_explanation`
- kind: change detector
- PR: #0000

The 13 gateway-wrapper and context-hint parameterizations pinned the exact response shape, so they failed when the route response gained the explanation summary, decision id and decision file. Wrapper and identity normalization is unchanged; the assertions now expect the added fields.
