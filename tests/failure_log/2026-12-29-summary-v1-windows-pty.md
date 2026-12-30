- date: 2026-12-29
- test: `tests/test_claude_smart_routing_v2.py::TestV2Launch::test_progress_summary_opt_in_is_launch_scoped`
- kind: test bug
- PR: #2784

Windows shards raised `NameError` because the test uses the POSIX-only PTY harness. The test now carries the same platform marker as the other harness tests.
