- date: 2026-12-10
- test: `tests/test_macos_cowork_harness.py::test_job_reuses_one_desktop_across_independently_reported_checks`
- kind: caught regression
- PR: #2274

A routing check could start a replacement Desktop without preserving the MCP policy or
connector checkpoint. MCP then checkpointed after the replacement had connected and missed
its only connection event. Keep the original policy backup through recovery and checkpoint
each MCP-enabled launch before it starts; the test runs the real connector log parser and
checks policy restoration after final shutdown.
