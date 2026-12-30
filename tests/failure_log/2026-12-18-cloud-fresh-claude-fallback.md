- date: 2026-12-18
- test: `tests/test_cloud.py::test_claude_without_live_terminal_only_falls_back_for_a_fresh_conversation`
- kind: caught regression
- PR: #2491

A fresh Claude conversation's new claim was probed even when terminal prerequisites were absent,
so an unwritable or missing state directory blocked the documented script fallback. Fresh IDs now
skip that unnecessary probe; explicit resumes still fail closed when the prior writer is uncertain.
