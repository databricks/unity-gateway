- date: 2026-12-15
- test: `tests/native_claude/mod_tests/register.test.ts` unreadable control acknowledgement
- kind: caught regression
- PR: #2289

A successful control command with an invalid acknowledgement left capture
unconfirmed with only a debug log. The registered-command test reproduced the
missing visible warning. Report that capture was not confirmed through the native
UI while preserving successful off, no feedback form and no confirmed report.
