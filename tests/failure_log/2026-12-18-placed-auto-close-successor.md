- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::a delayed Auto pane close cannot overwrite a newer manual report`
- kind: caught regression
- PR: #2484

The original handler never closed auto-main, so the test timed out waiting for closure. The replacement now closes the pane and checks report ownership before continuing after the close. A newer manual report keeps its text and submits task B when the older close finishes.
