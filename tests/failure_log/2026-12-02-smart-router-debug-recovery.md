- date: 2026-12-02
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[smart-router-debug.test.ts]`
- kind: caught regression
- PR: #1982

Resuming debug unnecessarily reloaded the frozen capture through Isaac, malformed pending
results blocked further questions, and a failed reset escaped without a user-visible error.
Persist context, validate saved results, and retain the current conversation after reset failure.
The companion capture already reused the original snapshot; no evidence replacement was observed.
