- date: 2026-12-17
- test: `tests/test_claude_mod.py::test_plugin_contains_mod_entry_point`
- kind: change detector
- PR: #2517

The test pinned the native mod's managed flag registry as
`SMART_ROUTING_CONFIG_KEYS`, the session-visible keys plus the retired effort
and prompt-route flags. `SMART_ROUTING_ENV_KEYS` is now the complete registry:
the setter and control-key assertions match it, and the mod no longer reads or
writes either retired flag.
