- date: 2026-12-17
- test: `tests/test_subagent_audit.py::test_clear_routing_artifacts_removes_audit_lock`
- kind: caught regression
- PR: #2288

Routing cleanup left its audit lock behind for both agents. Cleanup now removes
that lock along with the audit, canary and decisions, preserving unrelated files.
