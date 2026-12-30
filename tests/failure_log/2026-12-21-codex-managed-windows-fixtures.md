- date: 2026-12-21
- test: `tests/test_codex_managed_routing.py::test_managed_policy_detection_and_foreign_hook`
- kind: test bug
- PR: #2611

The policy path fixture assumed POSIX. It now redirects the platform-independent policy path helper.
