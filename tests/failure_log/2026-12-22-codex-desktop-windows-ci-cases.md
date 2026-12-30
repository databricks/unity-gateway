- date: 2026-12-22
- test: `tests/test_integration_contract.py::test_codex_desktop_windows_ci_is_blocking_and_installs_a_pinned_app`
- kind: change detector
- PR: #2617

The contract's expected Windows CI cases omitted the new routed-subagent journey. Added it to the expected collection.
