- date: 2026-12-17
- test: `tests/test_smart_routing_config.py::test_claude_only_versions_turn_codex_routing_off`
- kind: change detector
- PR: #2517

The test pinned Codex's routing-off preset as every `SMART_ROUTING_CONFIG_KEYS`
key at `0`. The retired keys are no longer managed, so the off preset is the
`SMART_ROUTING_ENV_KEYS` set at `0` with the visible-model and blank-policy
exceptions unchanged.
