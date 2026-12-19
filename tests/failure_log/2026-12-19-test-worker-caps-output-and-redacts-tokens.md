- date: 2026-12-19
- test: `tests/test_cloud_tasks.py::test_worker_caps_output_and_redacts_tokens`
- kind: caught regression
- PR: #2581

A 1 MiB answer without spaces stalled the worker during redaction. Match secret keys
only at identifier boundaries to avoid scanning every suffix. Exercise the actual
output limit and ensure redaction cannot expand the saved text beyond it.
