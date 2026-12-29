- date: 2026-12-29
- test: `tests/integration/test_ug_codex_desktop_macos.py::test_ug_codex_desktop_macos_session_commands`
- kind: change detector
- PR: #2683

The prior macOS CI artifact showed only `marketplaces` and `plugins` root labels changing; critical roots and hooks remained equal. Separate Windows issue evidence correlates the same config rewrite with Desktop plugin-marketplace sync, but the macOS artifact does not establish its writer. The assertion now allows only those roots while still rejecting other config changes and any hook-file changes.
