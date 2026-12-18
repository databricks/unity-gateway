- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[smart-router-debug.test.ts]`
- kind: caught regression
- PR: #1982

A failed initial checkpoint reported an unconfirmed capture although nothing had been sent, and a saved-state read error prevented the pane from opening. Native component cases reproduce both failures, keep the question and saved data, and recover after storage is available. Existing command cases also catch missing usage text and hints offered without an Isaac executable. The native runner requires all fixture handlers before the first engine call; correcting the new fixture registration preserves those assertions.
