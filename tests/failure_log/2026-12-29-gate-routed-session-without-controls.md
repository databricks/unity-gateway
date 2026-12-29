- date: 2026-12-29
- test: `tests/native_claude/mod_tests/routing-failure.test.ts`
- kind: change detector
- PR: #2782

The mod test engine gave routed spawns no session controls file, so the gate read the
inherited environment and denied. A routed session without a readable controls path now falls
back, as the acceptance spec requires for unresolvable controls, so the engine now provides a
clean `{}` controls file. The parity fixture also moved `file_missing` and `read_transient` to
unguarded, and the parity table no longer generates unguarded cases without a tool_use_id,
which the unguarded outcome already keeps.
