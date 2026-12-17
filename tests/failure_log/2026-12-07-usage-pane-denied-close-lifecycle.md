- date: 2026-12-07
- test: `tests/native_claude/mod_tests/savings.test.ts` denied-close lifecycle cases
- kind: caught regression
- PR: #2198

Clear, resume, routing toggles and an unplaced pane could clear the open flag
despite a denied close. After price expiry the surviving pane then stopped
observing routing OFF. All close paths now retain the flag until closure succeeds.
The four new native cases fail on b8d69a12 and pass with the fix, including with
the prompt unmounted. Existing button and fallback cases still pass.
