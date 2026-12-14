- date: 2026-12-11
- test: `tests/test_cowork_routing.py::test_profile_validation_failure_requires_explicit_retry`, `tests/test_cowork_routing.py::test_profile_edit_suppresses_stale_orchestration`, `tests/test_cowork_routing.py::test_explicit_off_wins_during_on_validation`
- kind: caught regression
- PR: #2290

Scope intentionally narrowed to current-profile candidates and preservation of explicit off.
Automatic recovery journeys and their native-only recovery queues were removed because that
behavior is no longer requested. Baseline native tests and concurrency/off constraints remain.
Restoring an empty, rejected or timed-out profile does not enable the same session: a new
session or explicit on must validate it. Changed candidates suppress stale orchestration
without prompt/compaction/status validation; child routing validates before selection.
Explicit off during a pending on validation must remain off when validation finishes.
