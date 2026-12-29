- date: 2026-12-29
- test: `tests/test_launcher.py::TestExecOrSpawn::test_codex_handoff_clears_only_ug_owned_summary_flag`
- kind: caught regression
- PR: #2784

A JSON-escaped NUL in a saved original crashed the nested handoff before cleanup. Unrepresentable originals now clear the injected value without entering the child environment.
