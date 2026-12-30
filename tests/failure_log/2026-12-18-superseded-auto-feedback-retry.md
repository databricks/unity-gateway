- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts` - a cancel/escape/open manual replacement reports superseded Auto preparation
- kind: caught regression
- PR: #2484

An Auto form superseded during target inspection returned success without placement. The active routing-off request stayed pending with no retry guidance. Superseded preparation now returns the existing actionable failure message.
