- date: 2026-12-18
- test: `tests/test_published_agent_config.py::TestLegacyCodexHooks::test_identical_foreign_hook_survives_legacy_upgrade`
- kind: caught regression
- PR: #2231

Matching a recorded hook hash removed every identical copy, including surplus
copies not delivered by UG. Bound removal and retained ownership to the
recorded count for each event and hook.
