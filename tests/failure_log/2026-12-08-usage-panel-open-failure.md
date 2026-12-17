- date: 2026-12-08
- test: `tests/native_claude/mod_tests/savings.test.ts` — /smart-router usage leaves routing unchanged with denied pane or unplaced pane
- kind: caught regression
- PR: #2206

Denied and unplaced panels reported missing estimates even when usage was ready.
Identify the panel-opening failure and retain the link to Claude's native `/usage`.
