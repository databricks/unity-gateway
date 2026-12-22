- date: 2026-12-21
- test: `tests/test_managed_config_overrides.py::TestGlobalManagedRun::test_resolves_the_target_and_persists_a_stripped_config`
- kind: caught regression
- PR: #2611

Codex without managed routing checked the protected hook runtime during global configure. Only the workspace's Codex routing opt-in now provisions hooks.
