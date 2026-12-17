- date: 2026-12-14
- test: `tests/test_cloud.py::test_deprecated_sandbox_flag_selects_the_sandbox_with_a_warning`
- kind: change detector
- PR: #2400

Removed, not fixed: `--sandbox` before the agent name was a deprecated alias that never shipped. It is now refused by test_unshipped_spellings_are_refused_before_any_sandbox_work.
