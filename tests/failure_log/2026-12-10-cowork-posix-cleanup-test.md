- date: 2026-12-10
- test: `tests/test_macos_cowork_harness.py::test_saved_desktop_never_signals_a_reused_non_desktop_pid`
- kind: test bug
- PR: #2274

The Windows unit shard ran this macOS process-cleanup test, which calls SIGKILL.
Windows Python does not expose that signal. Restrict this native POSIX test to
POSIX hosts, matching the adjacent process-handoff test. Its unrelated-PID safety
assertions still run on Linux and macOS; Desktop reuse remains macOS-only.
