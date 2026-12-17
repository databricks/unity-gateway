- date: 2026-12-10
- test: `tests/test_macos_cowork_harness.py::test_inference_and_mcp_apply_policy_before_launch_and_restore_after_exit`
- kind: caught regression
- PR: #2274

Inference skipped importing the task helpers and reapplying the MCP policy when a prior
policy backup existed. Import the helpers for every inference run, reapply the restriction
after configuration, and keep the first backup so final shutdown restores the original profile.
