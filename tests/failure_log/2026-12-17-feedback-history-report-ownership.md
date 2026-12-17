- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[feedback-target.test.ts]`
- kind: caught regression
- PR: #2484

A delayed restored-history lookup overwrote a newer report's target or reopened a
report already submitted in the same session. Claim ownership before inspection
and discard superseded results before changing the target or placing the form.
Component cases check replacement forms and direct submissions, including the
next report's outgoing task selector. They make no live upload claim.
