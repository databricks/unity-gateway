- date: 2026-12-11
- test: `tests/test_claude_launch_settings.py::test_windows_pinned_model_spills_settings_until_process_exits`
- kind: change detector
- PR: #2344

`launcher.exec_or_spawn` now removes `UCODE_QUIET_STARTUP` from the environment it hands the
agent (quiet mode is ug's own startup only, and must not leak into the Sandbox's agent or any ug
it runs). The Windows test replaced `launcher.os` with a `SimpleNamespace(name="nt")` that had no
`environ`, so the pop raised AttributeError. The fake namespace now carries an empty `environ`;
the assertions are unchanged.
