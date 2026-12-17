- date: 2026-12-10
- test: `tests/test_cowork_session_evidence.py::test_task_work_completion_rejects_background_launch_acknowledged_before_end_turn`
- kind: caught regression
- PR: #2274

A native Bash result can acknowledge a `run_in_background` launch before the assistant ends its
turn. That turn does not establish that the background process finished. Reject non-Agent
background launches because this repository has no supported native terminal receipt for them.
