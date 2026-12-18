- date: 2026-12-18
- test: `tests/test_codex_admin_hooks.py::test_managed_launch_binding_failure_is_optional_and_scoped`
- kind: caught regression
- PR: #2495

Failure to write the managed session blocked Codex startup. Catch only session-write
failures, warn once, and launch with routing off and no injected hooks. Component tests
cover stdio POSIX/Windows launcher behavior and ordinary TUI launch, successful binding,
late write failure, unrelated launch/readiness failures, cleanup, and environment scope.
The three write-failure cases fail on the original head. Native OS/MDM validation is not
claimed.
