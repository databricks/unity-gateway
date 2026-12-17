- date: 2026-12-17
- test: `tests/test_claude_mod.py::test_launch_options_resolve_versions_without_mutating_input`
- kind: change detector
- PR: #2517

The test pinned the launch-option key set as `SMART_ROUTING_CONFIG_KEYS` for
both the expected values and the unset-key list. The retired effort and
prompt-route keys no longer ride along, so both loops now range over
`SMART_ROUTING_ENV_KEYS`; unknown selectors still preserve inherited and
absent flags.
