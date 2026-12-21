- date: 2026-12-21
- test: `tests/native_claude/test_mod.py::test_direct_claude_applies_native_subagent_target`
- kind: caught regression
- PR: #2610

With identical native settings and a custom agent definition, Claude Code 2.1.290
sent the child request to the parent model while 2.1.325 used the selected
model. Direct hooks now check the running session's version before routing.
The native test requires ordinary delegation on the older pin and the exact
custom model on the newer pin. The UG launcher retains its own version policy.
