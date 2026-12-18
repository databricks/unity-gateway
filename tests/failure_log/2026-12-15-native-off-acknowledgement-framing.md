- date: 2026-12-15
- test: `tests/native_claude/mod_tests/register.test.ts` acknowledgement and actionable-error cases
- kind: caught regression
- PR: #2289

A warning before the control writer's JSON suppressed capture and hid the writer's
actionable error. Malformed acknowledgements also failed silently. Parse the final
nonempty line and log invalid acknowledgements without confirming capture or undoing
a successful off. The native checks reproduced all three failures before the fix.
