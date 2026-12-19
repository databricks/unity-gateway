- date: 2026-12-19
- test: `tests/test_cloud_tasks.py::test_do_not_delete_unowned_or_unsaved_task`
- kind: test bug
- PR: #2581

The assertion assumed a Unix newline even when Python wrote CRLF on Windows. Check the captured output against the platform newline so the test still verifies exact output.
