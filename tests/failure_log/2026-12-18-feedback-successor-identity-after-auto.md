- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::a pending manual form abandoned through Auto stays silent after replacement submission and Auto reselection`
- kind: caught regression
- PR: #2484

Selecting Auto after replacement feedback was submitted cleared its active form
token. An older delayed form then returned cancellation and retry guidance.
Retain the latest report identity independently of form cleanup. The deferred
placement case now submits the replacement and selects Auto before releasing
the old form; abandonment without a replacement still reports how to retry.
