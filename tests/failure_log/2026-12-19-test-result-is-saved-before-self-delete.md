- date: 2026-12-19
- test: `tests/test_cloud_tasks.py::test_result_is_saved_before_self_delete`
- kind: test bug
- PR: #2581

The assertion assumed a Unix newline even when Python wrote CRLF on Windows. Check the captured output against the platform newline so the test still verifies exact output.
