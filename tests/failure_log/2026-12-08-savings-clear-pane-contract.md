- date: 2026-12-08
- test: `tests/native_claude/mod_tests/savings.test.ts` - `/smart-router usage never waits for pending pricing or reports the previous session`
- kind: change detector
- PR: #2237

The test expected the usage command to refuse a new session after clear. Opening
an empty pane is now supported. It now requires an empty pane with no dollar
amounts, preserving the previous-session isolation check and pending-pricing coverage.
