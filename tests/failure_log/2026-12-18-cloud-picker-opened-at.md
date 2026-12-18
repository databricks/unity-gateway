- date: 2026-12-18
- test: `tests/test_cloud.py::test_bare_resume_follows_real_launch_order_not_agent_order`
- kind: caught regression
- PR: #2487

The picker branch stopped saving `opened_at`, so bare resume compared empty strings and always
chose Claude over a newer Codex. The shortcut is written with the time again, records from before
that fall back to the file's modification time, and the test drives real sequential launches
instead of hand-written timestamps.
