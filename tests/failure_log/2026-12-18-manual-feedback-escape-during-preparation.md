- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::manual escape during preparation prevents upload and permits a new report`
- kind: caught regression
- PR: #2484

A person-origin close during manual environment preparation left the old upload
active. That close now supersedes the manual request, preventing upload and
allowing a later report. Plugin-origin closure after successful submission keeps
the request active for delivery.
