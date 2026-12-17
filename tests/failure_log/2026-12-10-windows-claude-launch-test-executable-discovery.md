- date: 2026-12-10
- test: `tests/test_cli.py::TestWarmClaudeLaunchGatewayVerification::test_refresh_time_native_deny_recovers_through_writer_and_launch_settings`
- kind: test bug
- PR: #2270

The test captured Claude subprocess launches but did not provide the executable discovery result
that the Windows launch path requires before capture. Windows CI has no Claude Code executable on
PATH, so `_resolve_launch_binary` failed before the test could verify configuration recovery and
launch settings. The fix supplied `shutil.which("claude")` at the executable-discovery boundary.
The refresh-time test and its executable-discovery scaffolding were later removed when
mid-startup recovery coverage was retired. Production executable discovery remains unchanged.
