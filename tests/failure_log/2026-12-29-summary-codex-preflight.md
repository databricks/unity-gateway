- date: 2026-12-29
- test: `tests/test_agent_codex.py::TestCodexLaunch::test_nested_codex_login_probe_does_not_inherit_ug_summary_flag`
- kind: caught regression
- PR: #2784

A nested Codex login preflight inherited UG's Claude-only summary flag and marker. The login probe now restores the user's setting around its subprocess.
