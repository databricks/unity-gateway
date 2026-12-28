- date: 2026-12-28
- test: `tests/test_e2e.py::TestCopilotLaunch::test_launch_copilot_per_model`
- kind: test bug
- PR: #2708

All 17 model cases failed with `unknown option '--allow-all-mcp-server-instructions'` on a machine
running Copilot CLI 1.0.45. Copilot accepts that option from 1.0.66, and `ug copilot` requires
1.0.91, upgrading an older CLI or stopping before launch. The test runs Copilot directly, so it
skipped that check. It now reads the version with the environment it launches with (Copilot
self-updates into a per-user cache, so the version depends on `HOME`) and fails with an upgrade
message when Copilot is too old, or when its version can't be read.
