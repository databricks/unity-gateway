- date: 2026-12-24
- test: `tests/test_codex_desktop_controls_recovery.py::test_unexpected_owned_tool_failure_gets_reply_and_later_calls_still_work`
- kind: caught regression
- PR: [#2683](https://github.com/databricks/unity-gateway/pull/2683)

An unexpected owned-handler exception left its native tool request unanswered. The bridge now returns a failed result without raw diagnostics, remains usable for later calls, and forwards caller-owned tools unchanged.
