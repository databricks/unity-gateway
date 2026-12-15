- date: 2026-12-15
- test: `tests/native_claude/test_mod.py::test_auto_validation_native_confirmations[feedback-unsupported-submit]`
- kind: test bug
- PR: #2289

An offline callback check reproduced the probe failing to write a result when native off returned undefined. The probe now writes an empty JSON object so the existing reply assertion reports the missing guidance instead of waiting for a file. Valid replies and caught errors are preserved. The live TUI scenario was not run.
