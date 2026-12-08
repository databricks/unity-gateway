- date: 2026-12-08
- test: `tests/test_ci_live_contract.py::test_required_rollup_fails_closed`
- kind: change detector
- PR: #2231

The workflow contract test pinned the exact `required-e2e` condition. Adding the draft guard
changed that expression as intended, so the string assertion failed before checking rollup
behavior. Removed the implementation-specific assertion; condition behavior is covered by the
event and cancellation cases in `test_ci_live_contract.py`.
