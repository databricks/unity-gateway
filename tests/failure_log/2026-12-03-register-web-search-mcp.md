- date: 2026-12-03
- test: `tests/test_agent_claude.py::TestRegisterWebSearchMcp::test_clears_existing_then_adds`
- kind: change detector
- PR: #1881

The test expected removal without an existing user entry. Skipping that unnecessary
subprocess correctly broke the expectation. The fixture now seeds a stale generated
entry and supplies its ownership fingerprint, so the test covers replacement.
