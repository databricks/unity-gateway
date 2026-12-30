- date: 2026-12-29
- test: `tests/test_claude_smart_routing_v2.py::test_spawn_routing_parity_table`
- kind: change detector
- PR: #2782

The matrix treated an unguarded pick without a tool_use_id as applied by the Python hook. The
hook routes it as main does and audits it, but the mod never applies an unrecordable pick, so the
decision is `keep` as the fixture says. The decision now reads `apply` only with a tool_use_id,
and the audit assertion runs only where the matrix audits the pick.
