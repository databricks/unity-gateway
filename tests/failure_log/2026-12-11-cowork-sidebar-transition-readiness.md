- date: 2026-12-11
- test: `tests/test_macos_cowork_harness.py::test_slow_sidebar_transition_gets_time_without_repressing_toggle`
- kind: caught regression
- PR: #2274

A slow initial AX traversal and sidebar press consumed the navigation deadline before the sidebar appeared. Bound the transition separately inside the startup deadline and permit typed setup-readiness failures to use the existing confirmed-stop startup loop. Functional tasks never replay.
