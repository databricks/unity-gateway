- date: 2026-12-15
- test: `tests/integration/test_ug_configure_codex_desktop.py::test_ug_configure_codex_desktop_repeat_configure`
- kind: change detector
- PR: #2231

The accepted configure contract gives Desktop a separate catalog. Expect its owned path while retaining user-setting equality, catalog/config digests and silent repeat configuration. Runtime advice again includes the remote restart command.
