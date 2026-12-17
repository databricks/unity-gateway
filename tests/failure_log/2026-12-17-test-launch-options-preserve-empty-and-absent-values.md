- date: 2026-12-17
- test: `tests/test_claude_mod.py::test_launch_options_preserve_empty_and_absent_values`
- kind: change detector
- PR: #2517

The test expected launch options for the retired effort and prompt-route keys
and listed them as unset fallbacks. The keys are gone from the option schema,
so the expected options drop them and the unset list ranges over
`SMART_ROUTING_ENV_KEYS`; empty-versus-absent preservation is unchanged.
