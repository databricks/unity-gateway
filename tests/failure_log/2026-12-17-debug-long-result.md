- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[smart-router-debug.test.ts]`
- kind: caught regression
- PR: #1982

Answers larger than the 32 KiB result limit could be saved locally but rejected on resume. Bound saved UTF-8 text at a complete character and retain the same pending result for delivery.
