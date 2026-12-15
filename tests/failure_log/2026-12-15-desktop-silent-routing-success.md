- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_routed_desktop_spawn_is_silent_and_preserves_decision_logs`
- kind: caught regression
- PR: #2231

After the compact-notice change, the Desktop hook added `systemMessage`,
`permissionDecisionReason`, and a selected-model prefix to the child assignment. The native Codex
0.177.4 `PreToolUse` parser turns `systemMessage` into a warning entry. Its hook output schema
does not provide an activity-step field. Desktop now returns only the native model rewrite,
leaves the original task text untouched, and emits no success-notification fields. Routing
rationales remain in the existing decision record; the shared CLI notice is unchanged.
