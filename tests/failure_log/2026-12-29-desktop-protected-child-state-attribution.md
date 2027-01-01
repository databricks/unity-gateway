- date: 2026-12-29
- test: `tests/test_codex_desktop_routing.py::test_bound_child_attribution_preserves_protected_assignment_without_routing`
- kind: caught regression
- PR: #2683

Four component cases failed because the Desktop hook returned before stamping a
bound V2 child's public task name when its assignment was protected. Separate
authorized child metadata from model selection: a verified bound child retains
its on/off suffix while the message, explicit model, role and fork options pass
through unchanged. Missing plaintext still prevents routing and authentication;
unbound, invalid-transcript, blank-message and critical-config failures emit no
updated input. No task text is decrypted or inferred from a label. This repairs
metadata forwarding only; pinned native routing and live usage acceptance remain
unproven, and task-aware selection still needs a readable supported assignment.
