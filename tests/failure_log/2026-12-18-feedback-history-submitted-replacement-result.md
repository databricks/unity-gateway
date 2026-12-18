- date: 2026-12-18
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::a delayed history lookup cannot replace a newer submitted report`
- kind: caught regression
- PR: #2484

A delayed manual opening returned cancellation guidance after a newer report
had taken ownership. Suppress that old result while a replacement request exists;
keep the existing replacement target and upload assertions.
