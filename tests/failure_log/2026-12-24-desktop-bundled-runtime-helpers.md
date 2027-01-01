- date: 2026-12-24
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_session_commands`
- kind: test bug
- PR: #2683

Pinned-bundle discovery observed its real CLI at
codex-cli/CodexCLI.app/Contents/MacOS/codex, but a prefix match also selected native
exec-server, code-mode and other helper executables. Require the CLI's exact codex
basename while retaining native/executable/in-bundle checks and rejecting multiple
CLI candidates. Cover real helper basenames without weakening missing/duplicate
assertions. Runtime capability and GUI acceptance still require a fresh native run.
