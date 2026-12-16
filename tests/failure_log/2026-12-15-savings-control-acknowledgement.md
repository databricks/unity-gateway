- date: 2026-12-15
- test: `tests/native_claude/mod_tests/savings.test.ts` usage after command off
- kind: change detector
- PR: #2289

The control fixture returned empty output for native off, causing the expected
invalid-acknowledgement diagnostic to fail its no-errors assertion. Return the
native writer's structured transition result at this external process boundary.
Keep the assertions for logs, hidden routing content and unchanged accounting.
