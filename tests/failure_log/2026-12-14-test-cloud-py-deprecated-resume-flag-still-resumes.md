- date: 2026-12-14
- test: `tests/test_cloud.py::test_deprecated_resume_flag_still_resumes_with_a_warning`
- kind: change detector
- PR: #2400

Removed, not fixed: `--resume` before the agent name was a deprecated alias that never shipped. It is now refused by test_unshipped_spellings_are_refused_before_any_sandbox_work.
