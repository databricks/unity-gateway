- date: 2026-12-23
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::Escape while the Auto form is opening ends the report without a failure toast`
- kind: caught regression
- PR: #2484

On `f0b8b6bc`, Escape while the `/model` turn-off form was still opening made
`openAutoRoutingOff` return "Could not open the feedback form". register.ts hid it
only because Escape had already released the request. The open now returns no
failure for a cancelled request. The registered-path case fails only when both
guards are removed.
