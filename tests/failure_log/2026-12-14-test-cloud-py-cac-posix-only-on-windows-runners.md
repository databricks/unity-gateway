- date: 2026-12-14
- test: `tests/test_cloud.py::test_probe_reports_the_applied_config_and_keeps_stdout_a_single_json_object`
- kind: test bug
- PR: #2346

Windows unit shards ran the Sandbox-side config probe and the local wheel-install identity tests, which depend on `$HOME` and POSIX file URLs. `ug cloud` refuses Windows, so these now skip there, like the other POSIX-only cloud tests.
