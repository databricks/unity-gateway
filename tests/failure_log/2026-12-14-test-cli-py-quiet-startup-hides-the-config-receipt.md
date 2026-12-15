- date: 2026-12-14
- test: `tests/test_cli.py::TestLaunchReceipt::test_quiet_startup_keeps_the_receipt_and_the_fail_open_notice`
- kind: change detector
- PR: #2346

A Sandbox's ug printed its own `Coding agent config: <url> rev ...` line right after the launcher's
`Sandbox applied coding agent config ... matches local`, so the config showed twice. The remote
receipt is now an ordinary note that quiet startup hides; local launches still print it. The test's
assertions (no receipt without a config, fail-open notice kept) did not change, but its name and
docstring claimed the receipt stays under quiet startup, so it was renamed
`test_quiet_startup_keeps_the_fail_open_notice`. `test_quiet_startup_hides_the_receipt_but_normal_launch_shows_it`
covers the receipt in both modes.
