- date: 2026-12-21
- test: `tests/integration/test_ug_smart_routing_hooks.py::test_smart_routing_claude_route_subagent_hook`
- kind: change detector
- PR: #2497

The journey pinned the route-subagent-mod output to a closed set of keys. With
`canonical_model` returned by the live router, the output now also carries the selected model's
canonical name, so the journey failed on Claude Linux and Windows. The key set now allows
`canonical_model`, and the journey checks it is not empty when present.
