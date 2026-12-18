- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts` - a cancel/escape/open manual replacement reports superseded Auto preparation
- kind: caught regression
- PR: #2484

Cancelling or externally closing a manual replacement cleared the pending Auto routing-off request, hiding its completion result. Cancellation now applies only to routing-off forms.
