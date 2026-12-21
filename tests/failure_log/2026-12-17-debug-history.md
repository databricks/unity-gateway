- date: 2026-12-17
- test: `tests/native_claude/mod_tests/smart-router-debug.test.ts` — bounded history drops whole exchanges
- kind: caught regression
- PR: #1982

The third diagnostic request retained the tail of an earlier answer after its question and role label had been cut off. Store model history as complete exchanges and drop the oldest exchange when the history exceeds its bound. Feedback revisions retain every complete answer; existing string checkpoints still resume.
