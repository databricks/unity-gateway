- date: 2026-12-22
- test: `tests/test_codex_exec_smart_routing.py::test_headless_fallback_keeps_native_streams_status_and_environment`, `tests/test_cli.py::TestChildStdoutLaunch::test_unavailable_exec_routing_warns_and_preserves_native_io`
- kind: caught regression
- PR: #2650

Auto, first-prompt and legacy routing choices made previously valid headless
commands fail. Explicit routing on an outdated Codex also failed while managed
routing fell back. All now warn on stderr and run the original native exec command
unrouted, preserving input, output, exit status, opt-outs and hook trust.
