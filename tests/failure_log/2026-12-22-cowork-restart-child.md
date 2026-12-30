- date: 2026-12-22
- test: `tests/native_claude/cowork_display_tests/display.test.ts::a displaced child cannot start a stale save`
- kind: caught regression
- PR: #2476

A child from a replaced session state could save its stale snapshot over newer accounting. Its late completion can no longer schedule that save.
