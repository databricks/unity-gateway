- date: 2026-12-15
- test: `tests/test_codex_hook_approval.py::test_native_cleanup_timeout_preserves_installed_hook_and_manual_guidance`
- kind: caught regression
- PR: #2231

A second wait timeout after native app-server kill escaped the approval fallback. Catch TimeoutExpired at the approval boundary and close streams in a finally block even when cleanup fails. The hook remains installed and the CLI returns actionable manual guidance without a traceback.
