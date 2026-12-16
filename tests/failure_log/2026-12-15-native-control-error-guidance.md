- date: 2026-12-15
- test: `register.test.ts` actionable control errors; `test_native_off_reports_invalid_controls_as_a_structured_error`
- kind: caught regression
- PR: #2289

Native off discarded the control writer's permission and path guidance with its
raw diagnostics. The writer now returns handled errors in its structured result,
and the native command displays that message while retaining raw stderr in debug.
Both checks failed on the prior code. Unexpected errors retain generic retry guidance;
failed controls leave routing enabled and create no confirmed observation.
