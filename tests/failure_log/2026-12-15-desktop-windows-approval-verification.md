- date: 2026-12-15
- test: `tests/test_codex_hook_approval.py::test_native_does_not_confirm_approval_is_reported_honestly`
- kind: test bug
- PR: #2231

The Windows fixture supplied the POSIX command and never reached native persistence. Return the platform-selected command so the existing test reaches the write and proves missing native trust confirmation still reports manual approval.
