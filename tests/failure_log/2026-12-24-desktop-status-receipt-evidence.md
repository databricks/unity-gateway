- date: 2026-12-24
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_session_commands`
- kind: pending investigation
- PR: #2683

Pinned runtime launch reached a completed status command, but the assertion found
no native receipt. The failure occurred before saving current turn evidence, so
the uploaded artifact cannot distinguish absent invocation from an event-format
mismatch. Capture bounded focused turn/UI diagnostics on failure, preserving the
original assertion. Exclude reasoning, developer context and unrelated tool
outputs; retain only correlated router output. Root cause remains unverified;
no command behavior or receipt acceptance rule changed.
