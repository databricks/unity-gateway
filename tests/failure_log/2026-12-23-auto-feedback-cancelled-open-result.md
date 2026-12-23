- date: 2026-12-23
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::Escape while an Auto form opens returns no failure to the Auto caller`
- kind: caught regression
- PR: #2484

On `f0b8b6bc`, Escape while the `/model` turn-off form was still opening returned
"Could not open the feedback form" to register.ts. register.ts dropped it only
because Escape had already released the request. The open now returns no
failure for a cancelled request, as it does for a superseded one.
