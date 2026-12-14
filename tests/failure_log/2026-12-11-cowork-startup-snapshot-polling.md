- date: 2026-12-11
- test: `tests/test_macos_cowork_harness.py::test_accessibility_timeout_uses_remaining_wait_budget`
- kind: caught regression
- PR: #2342

A single startup snapshot subprocess timeout bypassed the readiness polling loop and immediately consumed a relaunch. Keep snapshot timeouts in the bounded polling path; setup action timeouts and exhausted readiness waits can still enter the existing launch controller.
