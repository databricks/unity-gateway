- date: 2026-12-29
- test: `tests/test_launcher.py::TestExecOrSpawn::test_codex_handoff_clears_only_ug_owned_summary_flag`
- kind: caught regression
- PR: #2784

A normal Codex handoff inherited the parent Claude session's UG-owned flag. Direct agent dispatch now clears marked values before the handoff, preserving user exports.
