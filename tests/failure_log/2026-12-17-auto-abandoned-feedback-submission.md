- date: 2026-12-17
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::Auto abandonment releases a history/environment/environment-error submission without releasing its replacement`
- kind: caught regression
- PR: #2484

Reselecting Auto while feedback preparation was pending left the submission busy
flag set. Later feedback and manual-model choices were blocked. Abandonment now
releases the request and its busy state immediately. Delayed completions cannot
clear a newer submission's state or submit the abandoned report. Controlled
history and successful/rejected environment reads cover the race.
