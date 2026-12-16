- date: 2026-12-15
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[register.test.ts]`
- kind: caught regression
- PR: #2289

The native routing-context case inherited cleared savings, effort and policy
fields at confirmation time. Freeze every routing parameter before disabling so
both handoffs retain the pre-off context, even without saved overrides.
