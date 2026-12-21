- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[subagent-routing.test.ts]`
- kind: test bug
- PR: #2468

The full-budget assertion ran on an engine without a clock. The case now provides
the native mock clock so the ten-second budget is measured from a known start.
The separate missing-clock case exercises the reduced fallback allowance.
