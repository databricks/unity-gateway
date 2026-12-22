- date: 2026-12-18
- test: `tests/test_cloud.py::test_explicit_live_resume_points_to_picker_instead_of_dropping_id`
- kind: caught regression
- PR: #2491

An explicit native resume of an already-running conversation suggested dropping arguments,
which could start another task. The error now points to the scoped session picker.
