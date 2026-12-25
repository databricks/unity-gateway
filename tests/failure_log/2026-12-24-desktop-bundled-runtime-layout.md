- date: 2026-12-24
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_session_commands`
- kind: test bug
- PR: #2683

The pinned native app passed two existing routing journeys, but the new command
test assumed a top-level Resources/codex executable that was absent. Discover
only executable native Codex files inside the pinned bundle's Resources tree;
reject missing, ambiguous, text or external-symlink candidates. Record the
bundle-relative path and retain public version/capability probes and full GUI
assertions. No standalone CLI or another app version substitutes for the bundle.
Local discovery coverage does not establish that the native journey passed.
