- date: 2026-12-15
- test: `tests/test_background_service.py::test_verified_remove_is_idempotent_and_checks_platform_stop[OS.MACOS]`
- kind: change detector
- PR: #2420

The cross-platform removal test simulates macOS on Windows, where Python has no `os.getuid`. The launchd path needs a uid to construct its test service label, so the macOS test case now supplies one. Native Windows and macOS runtime behavior is unchanged.
