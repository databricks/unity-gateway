- date: 2026-12-29
- test: `tests/test_launcher.py::test_relay_child_launch_drops_ug_owned_summary_flag`
- kind: caught regression
- PR: #2784

Relayed Claude and proxied Codex child launches inherited their parent session's UG-owned flag. Each child handoff now restores the prior setting during its launch.
