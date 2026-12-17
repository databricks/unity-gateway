- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_real_configure_scopes_prepare_catalog_without_installing_hook`
- kind: test bug
- PR: #2231

Static configure publishes its companion catalog through _windows_replace on Windows. The fixture mocked only the ordinary/POSIX writers, so the root privileged-write guard correctly rejected it. Isolate the Windows writer to the same checked temporary directory; retain all static/discovered scope, managed model and native metadata assertions.
