- date: 2026-12-29
- test: `tests/test_claude_smart_routing_v2.py::test_legacy_hook_enforces_nested_policy_before_claimed_mod_route`
- kind: caught regression
- PR: #2805

An early mod claim let the legacy hook skip a nested-spawn refusal while the mod was stalled. The legacy hook now checks refusals before consuming the claim, while fork and resume pass-throughs remain unrouted.
