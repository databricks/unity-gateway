- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[smart-router-debug.test.ts]`
- kind: caught regression
- PR: #1982

Resuming an unsupported-client investigation lost its feedback fallback and exposed Retry capture. Persist the unsupported status and use it when restoring and rendering the investigation. The existing unsupported-client case now resumes the saved investigation before starting a new one.
