- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::Auto cancellation of opening manual feedback reports how to retry`
- kind: caught regression
- PR: #2484

Selecting Auto while manual feedback waited for its initial target lookup returned
no form and no guidance. The command now reports that preparation was cancelled
and tells the user to retry `/isaac-feedback`. A later report selects its own task.
