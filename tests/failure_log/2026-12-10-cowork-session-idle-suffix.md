- date: 2026-12-10
- test: `tests/test_cowork_session_evidence.py::test_task_work_completion_rejects_native_activity_after_end_turn`
- kind: caught regression
- PR: #2274

Idle detection stopped at the last assistant end-turn and ignored later native activity.
Inspect the full current-task suffix and reject later assistant/user messages, tool receipts,
or follow-up commands so stale completion cannot authorize session reuse.
