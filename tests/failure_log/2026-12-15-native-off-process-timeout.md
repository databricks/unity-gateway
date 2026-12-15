- date: 2026-12-15
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[register.test.ts]` — `native off uses a deadline and lets a failed command retry`
- kind: caught regression
- PR: [#2289](https://github.com/databricks/unity-gateway/pull/2289)

Native off had no subprocess deadline, so a stalled control writer could hold later off commands. The regression found an undefined timeout. The writer now has a 30-second deadline; the component test checks that deadline, restored routing context and a fresh capture after a failed process result. It does not measure expiry of a real stalled child.
