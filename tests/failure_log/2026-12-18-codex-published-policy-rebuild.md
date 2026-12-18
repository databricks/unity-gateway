- date: 2026-12-18
- test: `tests/test_published_agent_config.py::test_published_codex_policy_is_composed_before_write_and_survives_retry`, `tests/test_published_agent_config.py::test_global_cli_stops_before_rebuild_when_prior_hook_policy_is_unreadable`
- kind: caught regression
- PR: #2495

Published global rebuilds briefly wrote requirements without external hooks or the
existing UG handlers. Unreadable prior policy also allowed the rebuild to continue.
Compose retained hook policy before the existing atomic write/rollback transaction;
refuse unreadable prior policy or ownership. Component tests exercise the public global
configure path, failure after the requirements write, interruption, and successful retry
with deliberate published-setting withdrawal. All five cases fail on the original head.
