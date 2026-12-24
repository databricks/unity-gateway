- date: 2026-12-24
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_session_commands`
- kind: pending investigation
- PR: #2683

The real status turn did not invoke the native control tool. The existing app log
retained only its last twenty thousand characters, omitting startup/handoff and
registration evidence. Preserve only validated bounded adapter metadata from the
complete log, including escaped stderr records, while retaining the existing
ordinary log tail. Reject raw values, unknown fields and surrounding log text.
This is diagnostic capture; native invocation root cause remains unresolved.
