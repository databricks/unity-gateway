- date: 2026-12-15
- test: `tests/test_codex_desktop_windows_hook.py::test_generated_windows_hook_executes_real_cli_from_spaced_python`
- kind: test bug
- PR: #2231

The isolated Windows shell fixture exposed only Python on PATH but selected a foreign
user catalog, requiring an unavailable Codex executable to prepare its replacement.
An authoritative native catalog in the disposable ProgramData directory now keeps
these shell/dispatch tests independent of catalog preparation. Native Windows execution
still requires a Windows runner.

Historical: the current fixture uses an isolated user catalog and temporary ProgramData, not the former authoritative ProgramData catalog.
