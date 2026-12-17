- date: 2026-12-17
- test: `tests/test_smart_routing_config.py::test_default_preset_attaches_the_policy_layer`
- kind: change detector
- PR: #2517

The test asserted the default preset resolves `ENABLE_SMART_ROUTING_EFFORT` to
`0`. The default revision carries no capabilities, so the assertion now checks
its `revision_capabilities` set is empty; the policy-layer and savings
assertions are unchanged.
