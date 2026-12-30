- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::an empty manual replacement keeps the placed Auto report target after a later task`
- kind: caught regression
- PR: #2484

After task A opened an Auto report and task B arrived, empty manual replacement left auto-main open. Pane cleanup now preserves the retained target; the manual report submits A without turning routing off.
