- date: 2026-12-07
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[savings.test.ts]`
- kind: change detector
- PR: #2198

The denied-savings-write case read the savings fixture's old above-prompt row
to assert the routing OFF confirmation. Savings now render in an on-demand
pane. The assertion reads the unchanged routing band instead, while the pane
still verifies that disabled routing has no savings amount.
